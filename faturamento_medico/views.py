from django.shortcuts import render, get_object_or_404, redirect
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.core.paginator import Paginator
from django.utils import timezone
from django.utils.formats import number_format
from django.utils.http import content_disposition_header
from django.http import HttpResponse, Http404, JsonResponse, FileResponse
from django.urls import reverse
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.views.decorators.http import require_GET, require_POST
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from io import BytesIO
from decimal import Decimal, InvalidOperation
import uuid
import time
import logging
import json
import os
import re
import unicodedata
from collections import defaultdict
from datetime import datetime, date, timedelta
from difflib import SequenceMatcher
from urllib.parse import urlencode
from .lote_utils import (
    faturamento_elegivel_lote,
    faturamento_tem_lote_interno,
    ids_lotes_internos,
    marcar_itens_faturamento_lote_ok,
)
from servicos_medicos.models import Convenio
from empresa.models import Empresa
from .forms import (
    FaturamentoMedicoForm,
    FaturamentoDocumentacaoForm,
    DocumentoAnexadoForm,
    ItemServicoForm,
    ItemServicoFormSet,
    LancamentoAnestesistaForm,
    ServicoDisponivelForm,
)
from .models import (
    ApelidoSolicitante,
    DocumentoAnexado,
    ExtratoPagamentoConvenio,
    FaturamentoMedico,
    ItemServico,
    LancamentoAnestesistaExame,
    Lote,
    MetaModalidadeSolicitante,
    ServicoDisponivel,
)
from .log_status_conferencia import (
    registrar_log_status_conferencia_item,
    serializar_logs_status_conferencia,
)
from .utils import processar_arquivos_com_gemini, processar_arquivos_com_ocr

logger = logging.getLogger(__name__)

_LIMITE_FATURAMENTOS_VINCULO_NF_EXPORT = 3500
_LIMITE_LINHAS_COLETA_EXCEL = 26000


class LancamentosExportLimiteExcedido(Exception):
    """Período/filtros geram mais linhas do que o Excel suporta neste servidor."""

    def __init__(self, qtd_linhas: int, limite: int):
        self.qtd_linhas = qtd_linhas
        self.limite = limite
        super().__init__(f'{qtd_linhas} linhas (limite {limite})')


def _moeda_br(valor):
    """Formata valor no padrão brasileiro com milhar: 2.100,00"""
    try:
        return number_format(valor or 0, decimal_pos=2, force_grouping=True, use_l10n=True)
    except (TypeError, ValueError):
        return '0,00'


def _lote_protocolo_faturamento_grid(faturamento, ids_internos):
    lote_val = (faturamento.lote or '').strip()
    return {
        'lote_convenio': '' if lote_val in ids_internos else lote_val,
        'protocolo': (faturamento.guia_lancada or '').strip(),
    }


def _nota_lote_linha_grid(faturamento, ids_internos):
    """Destaque na listagem: NF vinculada e/ou lote interno."""
    nota = (faturamento.nota_fiscal or '').strip()
    lote_val = (faturamento.lote or '').strip()
    lote_interno_id = lote_val if lote_val in ids_internos else ''
    lote_convenio = '' if lote_val in ids_internos else lote_val
    tem_nota = bool(nota)
    tem_lote_interno = bool(lote_interno_id)
    destacar = tem_nota or tem_lote_interno
    lote_rotulo = ''
    lote_url = ''
    if lote_interno_id:
        lote_rotulo = lote_interno_id
        try:
            lote_url = reverse('faturamento_medico:imprimir_lote', args=[int(lote_interno_id)])
        except (TypeError, ValueError):
            lote_url = ''
    elif tem_nota and lote_convenio:
        lote_rotulo = lote_convenio
    return {
        'tem_nota_fiscal': tem_nota,
        'nota_fiscal_numero': nota,
        'destacar_linha_nota_lote': destacar,
        'lote_rotulo': lote_rotulo,
        'lote_url': lote_url,
    }

# Status de agendamento fora da lista principal de faturamento
STATUS_AGENDAMENTO_CANCELADOS = (
    'Cancelado',
    'Desistência',
    'Desistencia',
    'Deletado',
    'Deleção',
    'Delecao',
)


def _q_status_agendamento_cancelados():
    q = Q()
    for status in STATUS_AGENDAMENTO_CANCELADOS:
        q |= Q(status_agendamento__iexact=status)
    return q


def _normalizar_status_conferencia_filtro(valor):
    """Converte string ou lista em lista de status de conferência."""
    if not valor:
        return []
    if isinstance(valor, (list, tuple)):
        return [str(s).strip() for s in valor if s and str(s).strip()]
    s = str(valor).strip()
    return [s] if s else []


def _status_conferencia_linha_aceita(status_label, status_filtro):
    """True se a linha passa no filtro (lista vazia = todos)."""
    lista = _normalizar_status_conferencia_filtro(status_filtro)
    if not lista:
        return True
    return (status_label or '').strip() in lista


def _q_filtro_status_conferencia(status, empresa_id=None):
    """Retorna Q para filtrar faturamentos por um status de conferência."""
    status = (status or '').strip()
    if not status:
        return Q()
    if status == 'CONFERIDO':
        return (
            Q(itens_servico__status_conferencia='CONFERIDO')
            | Q(itens_servico__conferido=True)
        ) & ~Q(itens_servico__status_conferencia='LOTE OK')
    if status == 'LOTE OK':
        ids_int = ids_lotes_internos(empresa_id) if empresa_id else set()
        q_lote = Q(itens_servico__status_conferencia='LOTE OK')
        if ids_int:
            q_lote |= Q(itens_servico__conferido=True, lote__in=ids_int)
        return q_lote
    return Q(
        itens_servico__status_conferencia=status,
        itens_servico__conferido=False,
    )


def _filtros_listagem_faturamento(request, use_session_fallback=False):
    """Lê filtros da listagem (GET; opcionalmente complementa com sessão)."""
    g = request.GET
    sess = request.session.get('faturamento_filters') or {} if use_session_fallback else {}

    def pick(key, default=''):
        # Parâmetro presente na URL (mesmo vazio) tem prioridade sobre a sessão
        if key in g:
            v = g.get(key)
            return str(v).strip() if v is not None else ''
        if use_session_fallback:
            sv = sess.get(key)
            if sv is not None and str(sv).strip():
                return str(sv).strip()
        return default

    if 'convenio' in g:
        convenios = [c.strip() for c in g.getlist('convenio') if c and str(c).strip()]
    elif use_session_fallback:
        convenios = _convenios_from_sess(sess.get('convenio'))
    else:
        convenios = []

    if 'status_conferencia' in g:
        status_conferencia = _normalizar_status_conferencia_filtro(g.getlist('status_conferencia'))
    elif use_session_fallback:
        status_conferencia = _normalizar_status_conferencia_filtro(sess.get('status_conferencia'))
    else:
        status_conferencia = []

    if 'exame' in g:
        exames = _normalizar_exames_filtro(g.getlist('exame'))
    elif use_session_fallback:
        exames = _normalizar_exames_filtro(sess.get('exame'))
    else:
        exames = []

    if 'modalidade' in g:
        modalidades = _parse_modalidades_filtro(request)
    elif use_session_fallback:
        modalidades = _modalidades_from_sess(sess.get('modalidade'))
    else:
        modalidades = []

    hoje = date.today()
    data_inicio = pick('data_inicio')
    data_fim = pick('data_fim')
    if not data_inicio:
        data_inicio = (
            (sess.get('data_inicio') if use_session_fallback else None)
            or hoje.replace(day=1).strftime('%Y-%m-%d')
        )
    if not data_fim:
        proximo_mes = hoje.replace(day=28) + timedelta(days=4)
        data_fim = (
            (sess.get('data_fim') if use_session_fallback else None)
            or (proximo_mes - timedelta(days=proximo_mes.day)).strftime('%Y-%m-%d')
        )

    return {
        'nome': pick('nome'),
        'guia': pick('guia'),
        'anestesista': pick('anestesista'),
        'status': pick('status'),
        'status_conferencia': status_conferencia,
        'lote': pick('lote'),
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'convenios': convenios,
        'codigo_relatorio': pick('codigo_relatorio'),
        'exames': exames,
        'modalidades': modalidades,
    }


def _query_export_faturamento(filtros):
    """Monta query string do export Excel a partir dos filtros efetivos da listagem."""
    params = []
    for key in (
        'nome', 'guia', 'anestesista', 'status', 'lote',
        'data_inicio', 'data_fim', 'codigo_relatorio',
    ):
        val = filtros.get(key)
        if val:
            params.append((key, val))
    for st in _normalizar_status_conferencia_filtro(filtros.get('status_conferencia')):
        params.append(('status_conferencia', st))
    for conv in filtros.get('convenios') or []:
        params.append(('convenio', conv))
    for mod in filtros.get('modalidades') or []:
        params.append(('modalidade', mod))
    return urlencode(params)


def _query_ranking_exames(filtros, *, incluir_exames: bool = True):
    """Query string para ranking (período/convênio; exames só na tela de ranking)."""
    params = []
    for key in (
        'nome', 'guia', 'anestesista', 'status', 'lote',
        'data_inicio', 'data_fim', 'codigo_relatorio',
    ):
        val = filtros.get(key)
        if val:
            params.append((key, val))
    for st in _normalizar_status_conferencia_filtro(filtros.get('status_conferencia')):
        params.append(('status_conferencia', st))
    for conv in filtros.get('convenios') or []:
        params.append(('convenio', conv))
    if incluir_exames:
        for ex in filtros.get('exames') or []:
            params.append(('exame', ex))
    for mod in filtros.get('modalidades') or []:
        params.append(('modalidade', mod))
    return urlencode(params)


def _query_relatorio_sedacao(filtros):
    """Query string do relatório de sedação (data início/fim e anestesista)."""
    params = []
    for key in ('data_inicio', 'data_fim', 'anestesista'):
        val = filtros.get(key)
        if val:
            params.append((key, val))
    return urlencode(params)


_FAT_LISTAGEM_FILTER_KEYS = (
    'nome', 'guia', 'codigo_relatorio', 'anestesista',
    'data_inicio', 'data_fim', 'status', 'status_conferencia', 'lote',
)


def _tem_filtros_na_query(request):
    """True se a URL traz parâmetros de filtro (mesmo vazios), exceto paginação."""
    if request.GET.get('limpar'):
        return False
    for key in _FAT_LISTAGEM_FILTER_KEYS:
        if key in request.GET:
            return True
    if 'convenio' in request.GET:
        return True
    if 'modalidade' in request.GET:
        return True
    # per_page sozinho não basta (sessão antiga gerava redirect infinito na URL seca)
    if request.GET.get('page'):
        return True
    return False


def _tem_filtros_ranking_na_query(request):
    if request.GET.get('limpar'):
        return False
    for key in _FAT_LISTAGEM_FILTER_KEYS:
        if key in request.GET:
            return True
    return (
        'convenio' in request.GET
        or 'exame' in request.GET
        or 'modalidade' in request.GET
    )


def _convenios_from_sess(raw) -> list[str]:
    if not raw:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        return [s] if s else []
    if isinstance(raw, (list, tuple)):
        return [str(c).strip() for c in raw if c and str(c).strip()]
    return []


def _modalidades_from_sess(raw) -> list[str]:
    if not raw:
        return []
    codigos_validos = _codigos_modalidade_filtro_validos()
    itens = raw if isinstance(raw, (list, tuple)) else [raw]
    out: list[str] = []
    for item in itens:
        texto = str(item).strip()
        if not texto:
            continue
        cod = _normalizar_codigo_modalidade(texto)
        if cod in codigos_validos and cod not in out:
            out.append(cod)
    return out


def _sanear_sessao_filtros_faturamento(request) -> None:
    """Remove chaves legadas da sessão (ex.: exame na listagem, convenio como string)."""
    sess = request.session.get('faturamento_filters')
    if not sess or not isinstance(sess, dict):
        return
    changed = False
    if sess.pop('exame', None) is not None:
        changed = True
    conv = sess.get('convenio')
    if isinstance(conv, str):
        sess['convenio'] = _convenios_from_sess(conv)
        changed = True
    if changed:
        request.session.modified = True


def _filtros_dict_from_session(sess):
    return {
        'nome': sess.get('nome') or '',
        'guia': sess.get('guia') or '',
        'anestesista': sess.get('anestesista') or '',
        'status': sess.get('status') or '',
        'status_conferencia': _normalizar_status_conferencia_filtro(sess.get('status_conferencia')),
        'lote': sess.get('lote') or '',
        'data_inicio': sess.get('data_inicio') or '',
        'data_fim': sess.get('data_fim') or '',
        'codigo_relatorio': sess.get('codigo_relatorio') or '',
        'convenios': _convenios_from_sess(sess.get('convenio')),
        'exames': [],
        'modalidades': _modalidades_from_sess(sess.get('modalidade')),
    }


def _query_listagem_faturamento(filtros, *, per_page=None):
    qs = _query_export_faturamento(filtros)
    if per_page:
        extra = urlencode({'per_page': per_page})
        qs = f'{qs}&{extra}' if qs else extra
    return qs


def _salvar_filtros_listagem_sessao(request, filtros, *, per_page='25'):
    request.session['faturamento_filters'] = {
        'nome': filtros.get('nome') or '',
        'guia': filtros.get('guia') or '',
        'anestesista': filtros.get('anestesista') or '',
        'status': filtros.get('status') or '',
        'status_conferencia': _normalizar_status_conferencia_filtro(filtros.get('status_conferencia')),
        'lote': filtros.get('lote') or '',
        'data_inicio': filtros.get('data_inicio') or '',
        'data_fim': filtros.get('data_fim') or '',
        'convenio': filtros.get('convenios') or [],
        'codigo_relatorio': filtros.get('codigo_relatorio') or '',
        'modalidade': filtros.get('modalidades') or [],
        'per_page': str(per_page),
    }
    request.session.modified = True


def _url_ftlistar_com_filtros_sessao(request):
    """URL da listagem com filtros efetivos (sessão + padrão do mês), evitando redirect em loop."""
    filtros = _filtros_listagem_faturamento(request, use_session_fallback=True)
    per_page = (request.session.get('faturamento_filters') or {}).get('per_page')
    url = reverse('faturamento_medico:ftlistar')
    qs = _query_listagem_faturamento(filtros, per_page=per_page)
    return f'{url}?{qs}' if qs else url


def _redirect_ftlistar_com_filtros_sessao(request):
    return redirect(_url_ftlistar_com_filtros_sessao(request))


def _aplicar_filtros_faturamento_qs(qs, filtros, empresa_id=None, *, aplicar_exames: bool = False):
    """Aplica os mesmos filtros da listagem ao queryset de faturamentos."""
    nome = filtros.get('nome') or ''
    guia = filtros.get('guia') or ''
    anestesista = filtros.get('anestesista') or ''
    status = filtros.get('status') or ''
    status_conferencia = filtros.get('status_conferencia') or []
    lote = filtros.get('lote') or ''
    data_inicio = filtros.get('data_inicio') or ''
    data_fim = filtros.get('data_fim') or ''
    convenios = filtros.get('convenios') or []
    codigo_relatorio = filtros.get('codigo_relatorio') or ''
    exames = filtros.get('exames') or []

    if nome:
        qs = qs.filter(Q(nome__icontains=nome))
    if guia:
        qs = qs.filter(guia__icontains=guia)
    if codigo_relatorio:
        qs = qs.filter(codigo_relatorio__icontains=codigo_relatorio)
    if anestesista:
        qs = qs.filter(anestesista__icontains=anestesista)
    if status:
        qs = qs.filter(status=status)
    if data_inicio:
        qs = qs.filter(data__gte=data_inicio)
    if data_fim:
        qs = qs.filter(data__lte=data_fim)
    if convenios:
        q_objects = Q()
        for conv in convenios:
            if conv:
                q_objects |= _q_convenio_filtro(conv)
        qs = qs.filter(q_objects)
    if lote == '__sem__':
        qs = qs.filter(Q(lote__isnull=True) | Q(lote=''))
    elif lote:
        qs = qs.filter(lote=lote)

    qs = qs.exclude(_q_status_agendamento_cancelados())

    if aplicar_exames and exames:
        q_ex = Q()
        for ex in exames:
            ex = (ex or '').strip()
            if not ex:
                continue
            q_ex |= Q(itens_servico__servico__iexact=ex)
            q_ex |= Q(itens_servico__isnull=True, servico__iexact=ex)
        if q_ex:
            qs = qs.filter(q_ex).distinct()

    if status_conferencia:
        q_status = Q()
        for st in _normalizar_status_conferencia_filtro(status_conferencia):
            q_status |= _q_filtro_status_conferencia(st, empresa_id)
        qs = qs.filter(q_status).distinct()
    return qs


def _q_convenio_filtro(nome: str) -> Q:
    """Correspondência exata de convênio (FUSEX não inclui FUSEX ISENTO / FUSEX PASS)."""
    conv = (nome or '').strip()
    if not conv:
        return Q()
    return Q(convenio__iexact=conv)


def _parse_codigos_relatorio_filtro(valor) -> list[str]:
    """Separa vários códigos de relatório (vírgula, ponto-e-vírgula ou quebra de linha)."""
    if not valor:
        return []
    if isinstance(valor, (list, tuple)):
        out: list[str] = []
        for item in valor:
            out.extend(_parse_codigos_relatorio_filtro(item))
        return list(dict.fromkeys(c for c in out if c))
    raw = str(valor).strip()
    if not raw:
        return []
    tokens = re.split(r'[,;\n\r\t]+', raw)
    return list(dict.fromkeys(t.strip() for t in tokens if t.strip()))


def _normalizar_exames_filtro(valor) -> list[str]:
    if valor is None:
        return []
    if isinstance(valor, (list, tuple)):
        out = [str(v).strip() for v in valor if v and str(v).strip()]
        return list(dict.fromkeys(out))
    s = str(valor).strip()
    return [s] if s else []


def _item_passa_filtro_exame(nome_procedimento: str, exames: list[str]) -> bool:
    if not exames:
        return True
    proc = (nome_procedimento or '').strip()
    return any(proc.lower() == ex.strip().lower() for ex in exames if ex)


def _exames_disponiveis_empresa(empresa_id) -> list[str]:
    if not empresa_id:
        return []
    from faturamento_medico.models import ItemServico

    return list(
        ItemServico.objects.filter(faturamento__empresa_id=empresa_id)
        .exclude(Q(servico__isnull=True) | Q(servico=''))
        .values_list('servico', flat=True)
        .distinct()
        .order_by('servico')[:500]
    )


def _aplicar_filtro_codigo_relatorio(qs, valor):
    codigos = _parse_codigos_relatorio_filtro(valor)
    if not codigos:
        return qs
    q = Q()
    for cod in codigos:
        q |= Q(codigo_relatorio__icontains=cod)
    return qs.filter(q)


def _stats_de_grid_linhas(grid_linhas):
    """Totais por convênio/anestesista a partir das linhas do grid (mesma base do RESUMO)."""
    from collections import defaultdict

    conv = defaultdict(lambda: {'total_valor': Decimal('0'), 'quantidade': 0})
    anest = defaultdict(lambda: {'total_valor': Decimal('0'), 'quantidade': 0})
    valor_total = Decimal('0')
    fat_ids = set()

    for linha in grid_linhas:
        try:
            valor = Decimal(str(linha.get('valor') or 0))
        except (InvalidOperation, ValueError, TypeError):
            valor = Decimal('0')
        valor_total += valor

        fat = linha.get('faturamento')
        if fat is not None:
            fat_ids.add(fat.id)

        nome_conv = ((getattr(fat, 'convenio', None) if fat else None) or '').strip() or 'Não informado'
        conv[nome_conv]['total_valor'] += valor
        conv[nome_conv]['quantidade'] += 1

        nome_anest = ((getattr(fat, 'anestesista', None) if fat else None) or '').strip()
        if nome_anest:
            anest[nome_anest]['total_valor'] += valor
            anest[nome_anest]['quantidade'] += 1

    stats_convenio = sorted(
        [
            {'convenio': k, 'total_valor': v['total_valor'], 'quantidade': v['quantidade']}
            for k, v in conv.items()
        ],
        key=lambda s: -float(s['total_valor'] or 0),
    )
    stats_anestesista = sorted(
        [
            {'anestesista': k, 'total_valor': v['total_valor'], 'quantidade': v['quantidade']}
            for k, v in anest.items()
        ],
        key=lambda s: -float(s['total_valor'] or 0),
    )
    for stat in stats_convenio:
        stat['total_valor_fmt'] = _moeda_br(stat.get('total_valor') or 0)
    for stat in stats_anestesista:
        stat['total_valor_fmt'] = _moeda_br(stat.get('total_valor') or 0)

    return {
        'stats_convenio': stats_convenio,
        'stats_anestesista': stats_anestesista,
        'valor_total': valor_total,
        'total_faturamentos': len(fat_ids),
    }


def _status_linha_faturamento(faturamento, item=None, ids_internos=None):
    tem_lote = faturamento_tem_lote_interno(faturamento, ids_internos=ids_internos)
    if item is not None:
        status_label, status_css = item.status_conferencia_badge()
        if tem_lote and (
            status_label in ('CONFERIDO', 'LOTE OK') or item.conferido
        ):
            return 'LOTE OK', ItemServico.STATUS_CONFERENCIA_CSS['LOTE OK']
        return status_label, status_css
    if not (faturamento.guia or '').strip():
        return 'FALTA DE GUIA', 'warning'
    if not faturamento.total:
        return 'FALTA DE VALOR NA TABELA', 'danger'
    return 'PENDENTE', 'secondary'


def _inferir_modalidade(procedimento, modalidade=''):
    """Código de modalidade (US, MR, …) a partir do campo ou do nome do procedimento."""
    mod = (modalidade or '').strip().upper()
    if mod and mod != '-':
        cod = _normalizar_codigo_modalidade(mod)
        if cod != 'OUTROS':
            return cod
    p = (procedimento or '').lower()
    if p.startswith('rm ') or 'resson' in p:
        return 'MR'
    if p.startswith('tc ') or 'tomograf' in p:
        return 'CT'
    if (
        p.startswith('us ')
        or 'ultrassom' in p
        or 'ultrassonograf' in p
        or 'doppler' in p
        or 'ecodoppl' in p
    ):
        return 'US'
    if p.startswith('rx ') or ' raio' in p or p.startswith('raio'):
        return 'CR'
    if 'mamograf' in p:
        return 'MG'
    if 'eletrocardiograma' in p or p.startswith('ecg'):
        return 'EC'
    if 'eletroencefalograma' in p or p.startswith('eeg'):
        return 'EG'
    return '-'


def _modalidade_faturamento_item(faturamento, item=None):
    mod = ''
    if item and item.modalidade:
        mod = item.modalidade
    if not mod:
        obs = faturamento.observacao or ''
        if 'Modalidade:' in obs:
            for parte in obs.splitlines():
                if parte.strip().lower().startswith('modalidade:'):
                    valor = parte.split(':', 1)[-1].strip()
                    if valor:
                        mod = valor
                        break
    procedimento = (item.servico if item else faturamento.servico) or ''
    return _inferir_modalidade(procedimento, mod)


MODALIDADES_SOLICITANTE = (
    ('US', 'Ultrassonografia'),
    ('CT', 'Tomografia'),
    ('MG', 'Mamografia'),
    ('CR', 'Raio X'),
    ('MR', 'Ressonância'),
    ('EG', 'EEG'),
    ('EC', 'ECG'),
)

METAS_MODALIDADES_SOLICITANTE = (
    ('MR', 'Ressonância'),
    ('US', 'Ultrassonografia'),
    ('CR', 'Raio X'),
    ('CT', 'Tomografia'),
    ('MG', 'Mamografia'),
    ('EG', 'EEG'),
)

# Colunas do ranking por modalidade (ordem fixa na tela/impressão).
RANKING_GRUPOS_MODALIDADE_SOLICITANTE = (
    ('MR', 'Ressonância'),
    ('CT', 'Tomografia'),
    ('US', 'Ultrassonografia'),
    ('MG_CR', 'Mamografia e Raio X'),
    ('DEMAIS', 'Demais'),
)

RANKING_TOP_OPCOES = (10, 20, 30)

ROTULOS_MODALIDADE_RELATORIO = {
    'US': 'US - ULTRASSON',
    'MR': 'MR - RESSONANCIA',
    'CR': 'CR - RAIO -X',
    'CT': 'CT - TOMOGRAFIA',
    'MG': 'MG - MAMOGRAFIA',
    'EC': 'EC - ECG',
    'EG': 'EG - EEG',
    'OUTROS': 'OUTROS',
}


def _normalizar_codigo_modalidade(codigo):
    cod = (codigo or '').strip().upper()
    cod = unicodedata.normalize('NFKD', cod)
    cod = ''.join(c for c in cod if not unicodedata.combining(c))
    aliases = {
        'RX': 'CR',
        'RAIO X': 'CR',
        'RAIO-X': 'CR',
        'RAIOX': 'CR',
        'RESSONANCIA': 'MR',
        'ULTRASSONOGRAFIA': 'US',
        'ULTRASSOM': 'US',
        'TOMOGRAFIA': 'CT',
        'MAMOGRAFIA': 'MG',
        'ELETROENCEFALOGRAMA': 'EG',
        'EEG': 'EG',
        'ELETROCARDIOGRAMA': 'EC',
        'ECG': 'EC',
    }
    if cod in aliases:
        cod = aliases[cod]
    elif cod == 'RX':
        cod = 'CR'
    return cod if cod and cod != '-' else 'OUTROS'


SOLICITANTE_NAO_INFORMADO = 'Não informado'
SOLICITANTE_SIMILARIDADE_MIN = 0.90


def _chave_nome_solicitante(texto: str) -> str:
    """Normaliza nome do solicitante para agrupar grafias repetidas."""
    bruto = (texto or '').strip()
    if not bruto:
        return '__sem__'
    t = _normalizar_texto_filtro(bruto)
    for prefixo in (
        'DR.', 'DR ', 'DRA.', 'DRA ', 'PROF.', 'PROF ', 'PROFA.', 'PROFA ',
        'MEDICO ', 'MEDICA ',
    ):
        if t.startswith(prefixo):
            t = t[len(prefixo):].strip()
    t = re.sub(r'^CRM\s*\d+\s*[-–./]?\s*', '', t, flags=re.I)
    t = re.sub(r'\s*\(?CRM\s*\d+\)?\s*', ' ', t, flags=re.I)
    t = re.sub(r'[^\w\s]', ' ', t)
    t = re.sub(r'\s+', ' ', t).strip()
    return t or '__vazio__'


def _primeiro_nome_compativel(a: str, b: str) -> bool:
    if a == b:
        return True
    if not a or not b:
        return False
    if len(a) > 4 and len(b) > 4 and a.rstrip('S') == b.rstrip('S'):
        return True
    return SequenceMatcher(None, a, b).ratio() >= 0.88


def _sobrenome_compativel(a: str, b: str) -> bool:
    if a == b:
        return True
    if SequenceMatcher(None, a, b).ratio() >= 0.84:
        return True
    min_len = min(len(a), len(b))
    if min_len >= 5 and a[:5] == b[:5]:
        return True
    return False


def _partes_meio_compativeis(partes_a: list[str], partes_b: list[str]) -> bool:
    meio_a = ' '.join(partes_a).strip()
    meio_b = ' '.join(partes_b).strip()
    if not meio_a or not meio_b:
        return True
    if meio_a == meio_b:
        return True
    return SequenceMatcher(None, meio_a, meio_b).ratio() >= 0.82


def _solicitantes_mesma_pessoa(chave_a: str, chave_b: str) -> bool:
    """True se dois nomes normalizados parecem ser o mesmo solicitante."""
    if chave_a == chave_b:
        return True
    if chave_a in ('__sem__', '__vazio__') or chave_b in ('__sem__', '__vazio__'):
        return False
    if SequenceMatcher(None, chave_a, chave_b).ratio() >= SOLICITANTE_SIMILARIDADE_MIN:
        return True
    partes_a = chave_a.split()
    partes_b = chave_b.split()
    if len(partes_a) < 2 or len(partes_b) < 2:
        return False
    if not _primeiro_nome_compativel(partes_a[0], partes_b[0]):
        return False
    if not _sobrenome_compativel(partes_a[-1], partes_b[-1]):
        return False
    return _partes_meio_compativeis(partes_a[1:-1], partes_b[1:-1])


def _chave_agrupamento_solicitante(texto: str) -> str:
    """
    Chave de agrupamento do solicitante.
    Usa primeiro + segundo nome (MARCO|ANTONIO) para unir grafias do mesmo médico
    com sobrenomes diferentes (PIMENTA/PIMENTEL/MENEZES).
    Sobrenomes isolados na lista de exclusão (ex.: SILVA) ficam em grupo aparte.
    """
    chave = _chave_nome_solicitante(texto)
    if chave in ('__sem__', '__vazio__'):
        return chave
    partes = chave.split()
    if len(partes) < 2:
        return chave
    primeiro = partes[0]
    if len(primeiro) >= 6 and primeiro.endswith('S'):
        primeiro = primeiro[:-1]
    sobrenome = partes[-1]
    sobrenomes_grupo_proprio = {'SILVA'}
    if len(partes) >= 3 and sobrenome in sobrenomes_grupo_proprio:
        return f'{primeiro}|{sobrenome}'
    if len(partes) >= 2:
        return f'{primeiro}|{partes[1]}'
    return f'{primeiro}|{sobrenome}'


def _escolher_nome_exibicao_solicitante(
    nomes: list[str],
    frequencias: dict[str, int] | None = None,
) -> str:
    """Escolhe o nome canônico do grupo (mais frequente no período)."""
    candidatos = sorted({(nome or '').strip() for nome in nomes if (nome or '').strip()})
    if not candidatos:
        return SOLICITANTE_NAO_INFORMADO
    if frequencias:
        return max(candidatos, key=lambda n: (frequencias.get(n, 0), len(n)))
    return max(candidatos, key=len)


def _carregar_mapa_apelidos(empresa_id):
    """Retorna (grafia -> apelido, apelido -> info com lista de grafias)."""
    if not empresa_id:
        return {}, {}
    grafia_para_apelido: dict[str, str] = {}
    apelido_info: dict[str, dict] = {}
    for row in ApelidoSolicitante.objects.filter(empresa_id=empresa_id).order_by('apelido', 'grafia'):
        grafia = (row.grafia or '').strip()
        apelido = (row.apelido or '').strip()
        if not grafia or not apelido:
            continue
        grafia_para_apelido[grafia] = apelido
        info = apelido_info.setdefault(apelido, {'apelido': apelido, 'grafias': []})
        if grafia not in info['grafias']:
            info['grafias'].append(grafia)
    for info in apelido_info.values():
        info['grafias'].sort(key=str.lower)
    return grafia_para_apelido, apelido_info


def _listar_apelidos_disponiveis(apelido_info: dict[str, dict]) -> list[dict]:
    return [
        {
            'nome': apelido,
            'variantes': info.get('grafias') or [],
            'qtd_variantes': len(info.get('grafias') or []),
            'tem_apelido': True,
        }
        for apelido, info in sorted(apelido_info.items(), key=lambda x: x[0].lower())
    ]


def _listar_grupos_apelidos_cadastrados(empresa_id, termo_busca: str = '') -> list[dict]:
    """Apelidos cadastrados agrupados, para revisão (apelido → grafias RIS)."""
    if not empresa_id:
        return []
    termo = _normalizar_texto_filtro(termo_busca)
    grupos: dict[str, list[str]] = defaultdict(list)
    for row in ApelidoSolicitante.objects.filter(empresa_id=empresa_id).order_by('apelido', 'grafia'):
        apelido = (row.apelido or '').strip()
        grafia = (row.grafia or '').strip()
        if not apelido or not grafia:
            continue
        grupos[apelido].append(grafia)

    lista = []
    for apelido, grafias in sorted(grupos.items(), key=lambda x: x[0].lower()):
        grafias_unicas = sorted(set(grafias), key=str.lower)
        if termo:
            texto = _normalizar_texto_filtro(
                apelido + ' ' + ' '.join(grafias_unicas)
            )
            if termo not in texto:
                continue
        qtd = len(grafias_unicas)
        lista.append({
            'apelido': apelido,
            'grafias': grafias_unicas,
            'qtd_grafias': qtd,
            'cadastro_automatico': qtd == 1 and grafias_unicas[0].casefold() == apelido.casefold(),
        })
    return lista


def _cadastrar_apelidos_automaticos_grafia_unica(
    empresa_id,
    raws,
    grafia_para_apelido: dict[str, str],
    frequencias=None,
) -> int:
    """
    Persiste apelido quando há apenas uma grafia RIS na sugestão (médico único).
    Retorna quantidade de grafias cadastradas.
    """
    if not empresa_id:
        return 0
    sugestoes = _sugerir_grupos_apelido(raws, grafia_para_apelido, frequencias)
    criados = 0
    for grupo in sugestoes:
        grafias = [g for g in (grupo.get('grafias') or []) if g]
        if len(grafias) != 1:
            continue
        grafia = grafias[0]
        if _lookup_apelido_grafia(grafia, grafia_para_apelido):
            continue
        apelido = (grupo.get('nome_sugerido') or grafia).strip() or grafia
        if ApelidoSolicitante.objects.filter(
            empresa_id=empresa_id,
            grafia=grafia,
        ).exclude(apelido=apelido).exists():
            continue
        ApelidoSolicitante.objects.update_or_create(
            empresa_id=empresa_id,
            grafia=grafia,
            defaults={'apelido': apelido},
        )
        grafia_para_apelido[grafia] = apelido
        criados += 1
    return criados


def _preparar_apelidos_solicitante_export(empresa_id, raws):
    """Só leitura — exportação não deve gravar apelidos nem alterar o banco."""
    try:
        grafia_para_apelido, apelido_info = _carregar_mapa_apelidos(empresa_id)
        grafia_para_apelido, apelido_info = _expandir_apelidos_com_grafias_periodo(
            grafia_para_apelido,
            apelido_info,
            raws,
        )
        return grafia_para_apelido, apelido_info, 0
    except Exception as exc:
        logger.warning('Apelidos export indisponíveis: %s', exc)
        return {}, {}, 0


def _preparar_apelidos_solicitante_periodo(empresa_id, raws, frequencias=None):
    """Carrega apelidos, cadastra automaticamente grafias únicas e expande o período."""
    grafia_para_apelido, apelido_info = _carregar_mapa_apelidos(empresa_id)
    qtd_auto = 0
    if empresa_id:
        qtd_auto = _cadastrar_apelidos_automaticos_grafia_unica(
            empresa_id,
            raws,
            grafia_para_apelido,
            frequencias,
        )
        if qtd_auto:
            grafia_para_apelido, apelido_info = _carregar_mapa_apelidos(empresa_id)
    grafia_para_apelido, apelido_info = _expandir_apelidos_com_grafias_periodo(
        grafia_para_apelido,
        apelido_info,
        raws,
    )
    return grafia_para_apelido, apelido_info, qtd_auto


def _preparar_apelidos_solicitante_periodo_ou_vazio(
    empresa_id,
    raws,
    frequencias=None,
    request=None,
    *,
    engolir_erros=False,
):
    """Não quebra relatório/export se apelidos falharem (migração, concorrência, etc.)."""
    try:
        return _preparar_apelidos_solicitante_periodo(empresa_id, raws, frequencias)
    except Exception as exc:
        from django.db import DatabaseError

        if not engolir_erros and not isinstance(exc, DatabaseError):
            raise
        logger.warning('Apelidos solicitante indisponíveis (coleta/export): %s', exc)
        if request is not None:
            from SaudeFinanceira.db_schema import capturar_erro_schema

            msg = capturar_erro_schema(exc, contexto='apelidos do solicitante')
            if msg:
                messages.warning(request, msg)
        return {}, {}, 0


def _sugerir_grupos_apelido(raws, grafia_para_apelido, frequencias=None) -> list[dict]:
    """Sugere agrupamentos automáticos para grafias ainda sem apelido."""
    nao_cadastrados = sorted({
        (raw or '').strip()
        for raw in raws
        if (raw or '').strip() and (raw or '').strip() not in grafia_para_apelido
    }, key=str.lower)
    if not nao_cadastrados:
        return []
    _, auto_grupos = _construir_grupos_solicitante_auto(nao_cadastrados, frequencias)
    sugestoes = []
    for nome, info in sorted(auto_grupos.items(), key=lambda x: x[0].lower()):
        if nome == SOLICITANTE_NAO_INFORMADO:
            continue
        grafias = [v for v in (info.get('variantes') or []) if v]
        if not grafias:
            continue
        sugestoes.append({
            'nome_sugerido': nome,
            'grafias': grafias,
            'qtd': len(grafias),
        })
    return sugestoes


def _construir_grupos_solicitante_auto(
    raws,
    frequencias: dict[str, int] | None = None,
) -> tuple[dict[str, str], dict[str, dict]]:
    """
    Agrupa nomes repetidos do solicitante por heurística (sem apelido cadastrado).
    Retorna (raw -> nome canônico, grupos por nome canônico).
    """
    por_chave = defaultdict(list)
    for raw in raws:
        original = (raw or '').strip()
        if not original:
            por_chave['__sem__'].append('')
            continue
        por_chave[_chave_agrupamento_solicitante(original)].append(original)

    chaves = [c for c in por_chave.keys() if c not in ('__sem__', '__vazio__')]
    pai = {c: c for c in chaves}

    def _find(chave):
        while pai[chave] != chave:
            pai[chave] = pai[pai[chave]]
            chave = pai[chave]
        return chave

    def _unir(a, b):
        ra, rb = _find(a), _find(b)
        if ra != rb:
            pai[rb] = ra

    chave_nome = {
        chave: _chave_nome_solicitante(max(por_chave[chave], key=len))
        for chave in chaves
    }
    buckets = defaultdict(list)
    for chave in chaves:
        buckets[chave.split('|', 1)[0]].append(chave)
    for bucket in buckets.values():
        for i, ca in enumerate(bucket):
            nome_a = chave_nome[ca]
            for cb in bucket[i + 1:]:
                if _solicitantes_mesma_pessoa(nome_a, chave_nome[cb]):
                    _unir(ca, cb)

    grupos_raw = defaultdict(list)
    for chave, nomes in por_chave.items():
        if chave in ('__sem__', '__vazio__'):
            grupos_raw[chave].extend(nomes)
            continue
        grupos_raw[_find(chave)].extend(nomes)

    mapeamento: dict[str, str] = {}
    grupos: dict[str, dict] = {}

    for chave, nomes in grupos_raw.items():
        variantes = sorted({n for n in nomes if n is not None})
        if chave in ('__sem__', '__vazio__') or not variantes:
            canonico = SOLICITANTE_NAO_INFORMADO
            variantes = ['']
        else:
            canonico = _escolher_nome_exibicao_solicitante(variantes, frequencias)
        if canonico in grupos:
            variantes = sorted(set(grupos[canonico]['variantes'] + variantes))
        grupos[canonico] = {
            'nome': canonico,
            'variantes': variantes,
            'qtd_variantes': len([v for v in variantes if v]),
        }
        for raw in variantes:
            mapeamento[raw] = canonico

    mapeamento[''] = SOLICITANTE_NAO_INFORMADO
    return mapeamento, grupos


def _expandir_apelidos_com_grafias_periodo(
    grafia_para_apelido: dict[str, str],
    apelido_info: dict[str, dict],
    raws,
) -> tuple[dict[str, str], dict[str, dict]]:
    """Inclui grafias do período com a mesma chave de agrupamento do apelido."""
    expandido_grafia = dict(grafia_para_apelido)
    expandido_info = {
        apelido: {
            'apelido': apelido,
            'grafias': list(info.get('grafias') or []),
        }
        for apelido, info in apelido_info.items()
    }
    chaves_por_apelido: dict[str, set[str]] = {}
    for apelido, info in expandido_info.items():
        chaves_por_apelido[apelido] = {
            _chave_agrupamento_solicitante(grafia)
            for grafia in info['grafias']
            if grafia
        }

    for raw in raws:
        grafia = (raw or '').strip()
        if not grafia:
            continue
        chave_grafia = _chave_agrupamento_solicitante(grafia)
        chave_lookup = grafia.casefold()
        if any(
            chave_lookup == (cadastrada or '').strip().casefold()
            for cadastrada in expandido_grafia.keys()
        ):
            continue
        for apelido, chaves in chaves_por_apelido.items():
            if chave_grafia not in chaves:
                continue
            expandido_grafia[grafia] = apelido
            cadastradas = expandido_info[apelido]['grafias']
            if grafia not in cadastradas:
                cadastradas.append(grafia)
            break

    for info in expandido_info.values():
        info['grafias'] = sorted(set(info.get('grafias') or []), key=str.lower)
    return expandido_grafia, expandido_info


def _lookup_apelido_grafia(grafia: str, grafia_para_apelido: dict[str, str]) -> str | None:
    original = (grafia or '').strip()
    if not original:
        return None
    if original in grafia_para_apelido:
        return grafia_para_apelido[original]
    chave = original.casefold()
    for cadastrada, apelido in grafia_para_apelido.items():
        if (cadastrada or '').strip().casefold() == chave:
            return apelido
    return None


def _construir_grupos_solicitante(
    raws,
    frequencias: dict[str, int] | None = None,
    empresa_id=None,
    grafia_para_apelido: dict[str, str] | None = None,
    apelido_info: dict[str, dict] | None = None,
) -> tuple[dict[str, str], dict[str, dict]]:
    """
    Agrupa solicitantes: apelidos cadastrados primeiro; demais grafias do período
    entram por agrupamento automático (nomes parecidos).
    """
    if grafia_para_apelido is None or apelido_info is None:
        grafia_para_apelido, apelido_info = _carregar_mapa_apelidos(empresa_id)

    mapeamento: dict[str, str] = {}
    grupos: dict[str, dict] = {}

    for apelido, info in apelido_info.items():
        variantes = list(info.get('grafias') or [])
        grupos[apelido] = {
            'nome': apelido,
            'variantes': variantes,
            'qtd_variantes': len(variantes),
            'tem_apelido': True,
        }
        for grafia in variantes:
            mapeamento[grafia] = apelido

    sem_apelido: list[str] = []
    for raw in raws:
        grafia = (raw or '').strip()
        if not grafia:
            continue
        if _lookup_apelido_grafia(grafia, grafia_para_apelido):
            continue
        sem_apelido.append(grafia)

    if sem_apelido:
        mapa_auto, grupos_auto = _construir_grupos_solicitante_auto(sem_apelido, frequencias)
        for raw, canon in mapa_auto.items():
            if raw not in mapeamento:
                mapeamento[raw] = canon
        for nome, info in grupos_auto.items():
            if nome == SOLICITANTE_NAO_INFORMADO:
                continue
            if nome in grupos:
                variantes = sorted(set(grupos[nome]['variantes'] + info.get('variantes') or []))
                grupos[nome]['variantes'] = variantes
                grupos[nome]['qtd_variantes'] = len([v for v in variantes if v])
            else:
                variantes = list(info.get('variantes') or [])
                grupos[nome] = {
                    'nome': nome,
                    'variantes': variantes,
                    'qtd_variantes': len([v for v in variantes if v]),
                    'tem_apelido': False,
                }

    mapeamento[''] = SOLICITANTE_NAO_INFORMADO
    if SOLICITANTE_NAO_INFORMADO not in grupos:
        grupos[SOLICITANTE_NAO_INFORMADO] = {
            'nome': SOLICITANTE_NAO_INFORMADO,
            'variantes': [''],
            'qtd_variantes': 0,
            'tem_apelido': False,
        }
    return mapeamento, grupos


def _canonico_solicitante(
    raw,
    mapeamento: dict[str, str],
    grafia_para_apelido: dict[str, str] | None = None,
):
    original = (raw or '').strip()
    if not original:
        return SOLICITANTE_NAO_INFORMADO
    if original in mapeamento:
        return mapeamento[original]
    chave = original.casefold()
    for grafia, apelido in mapeamento.items():
        if (grafia or '').strip().casefold() == chave:
            return apelido
    return mapeamento.get(original, original)


def _filtrar_por_solicitantes(qs, solicitantes_sel, grupos: dict[str, dict]):
    if not solicitantes_sel:
        return qs
    q_sol = Q()
    for selecionado in solicitantes_sel:
        if selecionado == SOLICITANTE_NAO_INFORMADO:
            q_sol |= Q(medico_solicitante__isnull=True) | Q(medico_solicitante='')
            continue
        info = grupos.get(selecionado)
        variantes = info['variantes'] if info else [selecionado]
        for variante in variantes:
            if variante:
                q_sol |= Q(medico_solicitante__iexact=variante)
    return qs.filter(q_sol) if q_sol else qs


def _filtrar_por_medicos(qs, medicos_sel):
    if not medicos_sel:
        return qs
    q_med = Q()
    for selecionado in medicos_sel:
        if selecionado == SOLICITANTE_NAO_INFORMADO:
            q_med |= Q(medico__isnull=True) | Q(medico='')
            continue
        q_med |= Q(medico__iexact=selecionado)
    return qs.filter(q_med) if q_med else qs


def _filtrar_por_convenios(qs, convenios_sel):
    if not convenios_sel:
        return qs
    q = Q()
    for conv in convenios_sel:
        q |= _q_convenio_filtro(conv)
    return qs.filter(q) if q else qs


def _listar_convenios_periodo(qs_periodo):
    nomes = {
        (c or '').strip()
        for c in qs_periodo.values_list('convenio', flat=True).distinct()
        if (c or '').strip()
    }
    return sorted(nomes, key=str.lower)


def _codigos_modalidade_filtro_validos():
    return {codigo for codigo, _ in MODALIDADES_SOLICITANTE} | {'OUTROS'}


def _parse_modalidades_filtro(request) -> list[str]:
    codigos_validos = _codigos_modalidade_filtro_validos()
    selecionados = []
    for raw in request.GET.getlist('modalidade'):
        texto = str(raw).strip()
        if not texto:
            continue
        codigo = _normalizar_codigo_modalidade(texto)
        if codigo in codigos_validos and codigo not in selecionados:
            selecionados.append(codigo)
    return selecionados


def _modalidade_permitida(codigo_normalizado: str, modalidades_sel: list[str]) -> bool:
    if not modalidades_sel:
        return True
    cod = _normalizar_codigo_modalidade(codigo_normalizado)
    principais = {c for c, _ in MODALIDADES_SOLICITANTE}
    sel_principais = [m for m in modalidades_sel if m != 'OUTROS']
    want_outros = 'OUTROS' in modalidades_sel
    if cod in sel_principais:
        return True
    if want_outros and (cod == 'OUTROS' or cod not in principais):
        return True
    return False


def _codigo_modalidade_faturamento_item(faturamento, item=None) -> str:
    return _normalizar_codigo_modalidade(_modalidade_faturamento_item(faturamento, item))


def _listar_nomes_medico_periodo(qs_periodo) -> list[str]:
    return sorted({
        (nome or '').strip() or SOLICITANTE_NAO_INFORMADO
        for nome in qs_periodo.values_list('medico', flat=True).distinct()
    }, key=str.lower)


def _rotulo_medico_faturamento(faturamento) -> str:
    nome = (faturamento.medico or '').strip()
    return nome or SOLICITANTE_NAO_INFORMADO

MESES_PT = (
    '', 'Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho',
    'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro',
)


def _periodo_abrange_mais_de_um_mes(data_inicio: date, data_fim: date) -> bool:
    if data_inicio > data_fim:
        data_inicio, data_fim = data_fim, data_inicio
    return (data_inicio.year, data_inicio.month) != (data_fim.year, data_fim.month)


def _meses_no_periodo(data_inicio: date, data_fim: date) -> list[tuple[int, int]]:
    if data_inicio > data_fim:
        data_inicio, data_fim = data_fim, data_inicio
    meses = []
    cursor = data_inicio.replace(day=1)
    fim = data_fim.replace(day=1)
    while cursor <= fim:
        meses.append((cursor.year, cursor.month))
        if cursor.month == 12:
            cursor = cursor.replace(year=cursor.year + 1, month=1)
        else:
            cursor = cursor.replace(month=cursor.month + 1)
    return meses


def _rotulo_mes_ano(ano: int, mes: int) -> str:
    nome = MESES_PT[mes] if 1 <= mes <= 12 else str(mes)
    return f'{nome}/{ano}'


def _montar_modalidades_card(dados_mes, codigos_modalidade, labels_modalidade):
    modalidades = []
    for codigo in codigos_modalidade:
        qtd = dados_mes['modalidades'].get(codigo, 0)
        if qtd:
            modalidades.append({
                'codigo': codigo,
                'label': labels_modalidade.get(codigo, codigo),
                'quantidade': qtd,
            })
    if dados_mes.get('outros'):
        modalidades.append({
            'codigo': 'OUTROS',
            'label': 'Outros',
            'quantidade': dados_mes['outros'],
        })
    return modalidades


def _carregar_metas_solicitante(empresa_id) -> dict[str, dict[str, int]]:
    metas = {}
    if not empresa_id:
        return metas
    for row in MetaModalidadeSolicitante.objects.filter(empresa_id=empresa_id):
        metas.setdefault(row.solicitante, {})[row.modalidade] = row.meta
    return metas


def _metas_solicitante_grupo(metas_map, solicitante, grupos):
    """Metas cadastradas para o solicitante (inclui grafias do grupo)."""
    nomes = {solicitante}
    info = grupos.get(solicitante) or {}
    for variante in info.get('variantes') or []:
        if variante:
            nomes.add(variante)
    for nome_grupo, dados in grupos.items():
        if nome_grupo == solicitante:
            continue
        variantes = dados.get('variantes') or []
        if solicitante in variantes or any(v in nomes for v in variantes):
            nomes.add(nome_grupo)
            nomes.update(v for v in variantes if v)
    agregado = {}
    for nome in nomes:
        for codigo, valor in (metas_map.get(nome) or {}).items():
            agregado[codigo] = max(agregado.get(codigo, 0), valor)
    return agregado


def _realizado_por_modalidade(dados_resumo) -> dict[str, int]:
    return {
        codigo: qtd
        for codigo, qtd in dados_resumo.get('modalidades', {}).items()
        if qtd
    }


def _enriquecer_modalidades_com_meta(modalidades, realizado_map, metas_solicitante):
    metas = metas_solicitante or {}
    por_codigo = {item['codigo']: item for item in modalidades}
    for codigo, label in METAS_MODALIDADES_SOLICITANTE:
        meta_val = metas.get(codigo)
        if not meta_val:
            continue
        qtd = realizado_map.get(codigo, por_codigo.get(codigo, {}).get('quantidade', 0))
        faltam = max(0, meta_val - qtd)
        atingiu = qtd >= meta_val
        dados_meta = {
            'meta': meta_val,
            'atingiu_meta': atingiu,
            'status_label': 'Meta batida' if atingiu else f'Faltam {faltam}',
            'status_css': 'success' if atingiu else 'danger',
        }
        if codigo in por_codigo:
            por_codigo[codigo].update(dados_meta)
        else:
            modalidades.append({
                'codigo': codigo,
                'label': label,
                'quantidade': qtd,
                **dados_meta,
            })
    return modalidades


def _lista_metas_from_dict(metas_modalidade, realizado_map=None):
    realizado_map = realizado_map or {}
    itens = []
    for codigo, label in METAS_MODALIDADES_SOLICITANTE:
        meta = metas_modalidade.get(codigo)
        if not meta:
            continue
        qtd = realizado_map.get(codigo, 0)
        faltam = max(0, meta - qtd)
        atingiu = qtd >= meta
        itens.append({
            'codigo': codigo,
            'label': label,
            'meta': meta,
            'quantidade': qtd,
            'faltam': faltam,
            'atingiu_meta': atingiu,
            'status_label': 'Meta batida' if atingiu else f'Faltam {faltam}',
            'status_css': 'success' if atingiu else 'danger',
        })
    return itens


def _resumo_metas_solicitante(metas_list):
    if not metas_list:
        return None
    total = len(metas_list)
    atingidas = sum(1 for meta in metas_list if meta['atingiu_meta'])
    pendentes = total - atingidas
    if atingidas == total:
        return {
            'total': total,
            'atingidas': atingidas,
            'pendentes': pendentes,
            'status': 'atingida',
            'label': 'Todas as metas batidas',
            'css': 'success',
        }
    if atingidas == 0:
        return {
            'total': total,
            'atingidas': atingidas,
            'pendentes': pendentes,
            'status': 'nao_atingida',
            'label': 'Nenhuma meta batida',
            'css': 'danger',
        }
    return {
        'total': total,
        'atingidas': atingidas,
        'pendentes': pendentes,
        'status': 'parcial',
        'label': f'{atingidas} de {total} metas batidas',
        'css': 'warning',
    }


def _metas_form_solicitante(solicitante, metas_map, grupos=None):
    metas = _metas_solicitante_grupo(metas_map, solicitante, grupos or {})
    return [
        {
            'codigo': codigo,
            'label': label,
            'valor': metas.get(codigo, ''),
        }
        for codigo, label in METAS_MODALIDADES_SOLICITANTE
    ]


def _url_retorno_apelido_solicitante(request) -> str:
    origem = (request.POST.get('origem') or '').strip()
    redirect_qs = (request.POST.get('redirect_qs') or '').strip()
    lista_q = (request.POST.get('lista_q') or '').strip()
    if origem == 'lista_apelidos':
        url = reverse('faturamento_medico:listar_apelidos_solicitante')
        params = []
        if lista_q:
            params.append(('q', lista_q))
        if redirect_qs:
            params.append(('redirect_qs', redirect_qs))
        return f'{url}?{urlencode(params)}' if params else url
    url = reverse('faturamento_medico:listar_exames_por_solicitante')
    return f'{url}?{redirect_qs}' if redirect_qs else url


def _grafias_apelido_post(request) -> list[str]:
    grafias = {
        g.strip()
        for g in request.POST.getlist('grafias')
        if g and str(g).strip()
    }
    for linha in (request.POST.get('grafias_novas') or '').splitlines():
        g = linha.strip()
        if g:
            grafias.add(g)
    return sorted(grafias, key=str.lower)


def _salvar_apelido_solicitante(request):
    from django.db import transaction

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('faturamento_medico:listar_exames_por_solicitante')

    apelido = (request.POST.get('apelido') or '').strip()
    grafias = _grafias_apelido_post(request)
    apelido_anterior = (request.POST.get('apelido_anterior') or '').strip()

    destino = _url_retorno_apelido_solicitante(request)

    if not apelido:
        messages.error(request, 'Informe o apelido do solicitante.')
        return redirect(destino)
    if not grafias:
        messages.error(request, 'Selecione ao menos uma grafia do RIS.')
        return redirect(destino)

    conflitos = ApelidoSolicitante.objects.filter(
        empresa_id=empresa_id,
        grafia__in=grafias,
    ).exclude(apelido=apelido)
    if apelido_anterior and apelido_anterior != apelido:
        conflitos = conflitos.exclude(apelido=apelido_anterior)
    if conflitos.exists():
        nomes = ', '.join(sorted({c.grafia for c in conflitos[:5]}))
        messages.error(
            request,
            f'Alguma grafia já pertence a outro apelido: {nomes}.',
        )
        return redirect(destino)

    with transaction.atomic():
        if apelido_anterior and apelido_anterior != apelido:
            ApelidoSolicitante.objects.filter(
                empresa_id=empresa_id,
                apelido=apelido_anterior,
            ).update(apelido=apelido)
            MetaModalidadeSolicitante.objects.filter(
                empresa_id=empresa_id,
                solicitante=apelido_anterior,
            ).update(solicitante=apelido)

        chave_apelido = apelido_anterior or apelido
        ApelidoSolicitante.objects.filter(
            empresa_id=empresa_id,
            apelido=chave_apelido,
        ).exclude(grafia__in=grafias).delete()

        for grafia in grafias:
            ApelidoSolicitante.objects.update_or_create(
                empresa_id=empresa_id,
                grafia=grafia,
                defaults={'apelido': apelido},
            )

    messages.success(
        request,
        f'Apelido "{apelido}" salvo com {len(grafias)} grafia(s).',
    )
    return redirect(destino)


def _excluir_apelido_solicitante(request):
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('faturamento_medico:listar_exames_por_solicitante')

    apelido = (request.POST.get('apelido') or '').strip()
    destino = _url_retorno_apelido_solicitante(request)
    if not apelido:
        messages.error(request, 'Apelido não informado.')
        return redirect(destino)

    qtd, _ = ApelidoSolicitante.objects.filter(
        empresa_id=empresa_id,
        apelido=apelido,
    ).delete()
    MetaModalidadeSolicitante.objects.filter(
        empresa_id=empresa_id,
        solicitante=apelido,
    ).delete()
    if qtd:
        messages.success(request, f'Apelido "{apelido}" removido ({qtd} grafia(s) desvinculada(s)).')
    else:
        messages.warning(request, f'Nenhum registro encontrado para o apelido "{apelido}".')
    return redirect(destino)


def _juntar_apelidos_solicitante(request):
    from django.db import transaction

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('faturamento_medico:listar_exames_por_solicitante')

    destino = _url_retorno_apelido_solicitante(request)
    apelidos = sorted({
        (a or '').strip()
        for a in request.POST.getlist('apelidos_juntar')
        if (a or '').strip()
    }, key=str.lower)
    apelido_final = (request.POST.get('apelido_final') or '').strip()

    if len(apelidos) < 2:
        messages.error(request, 'Selecione ao menos dois apelidos para juntar.')
        return redirect(destino)
    if not apelido_final:
        messages.error(request, 'Informe o apelido único após a união.')
        return redirect(destino)

    cadastrados = set(
        ApelidoSolicitante.objects.filter(empresa_id=empresa_id)
        .values_list('apelido', flat=True)
        .distinct()
    )
    apelidos_validos = [a for a in apelidos if a in cadastrados]
    if len(apelidos_validos) < 2:
        messages.error(request, 'Apelidos selecionados inválidos ou já unificados.')
        return redirect(destino)

    rows = ApelidoSolicitante.objects.filter(
        empresa_id=empresa_id,
        apelido__in=apelidos_validos,
    )
    grafias = sorted({(r.grafia or '').strip() for r in rows if (r.grafia or '').strip()}, key=str.lower)
    if not grafias:
        messages.error(request, 'Nenhuma grafia encontrada nos apelidos selecionados.')
        return redirect(destino)

    outros = ApelidoSolicitante.objects.filter(
        empresa_id=empresa_id,
        grafia__in=grafias,
    ).exclude(apelido__in=apelidos_validos)
    if outros.exists():
        nomes = ', '.join(sorted({o.apelido for o in outros[:5]}))
        messages.error(
            request,
            f'Alguma grafia já pertence a outro apelido fora da seleção: {nomes}.',
        )
        return redirect(destino)

    with transaction.atomic():
        for antigo in apelidos_validos:
            if antigo == apelido_final:
                continue
            for meta in MetaModalidadeSolicitante.objects.filter(
                empresa_id=empresa_id,
                solicitante=antigo,
            ):
                destino_meta, criada = MetaModalidadeSolicitante.objects.get_or_create(
                    empresa_id=empresa_id,
                    solicitante=apelido_final,
                    modalidade=meta.modalidade,
                    defaults={'meta': meta.meta},
                )
                if not criada and meta.meta > (destino_meta.meta or 0):
                    destino_meta.meta = meta.meta
                    destino_meta.save(update_fields=['meta'])
            MetaModalidadeSolicitante.objects.filter(
                empresa_id=empresa_id,
                solicitante=antigo,
            ).delete()

        ApelidoSolicitante.objects.filter(
            empresa_id=empresa_id,
            apelido__in=apelidos_validos,
        ).delete()
        for grafia in grafias:
            ApelidoSolicitante.objects.create(
                empresa_id=empresa_id,
                apelido=apelido_final,
                grafia=grafia,
            )

    messages.success(
        request,
        f'Unidos {len(apelidos_validos)} apelido(s) em "{apelido_final}" '
        f'({len(grafias)} grafia(s) no RIS).',
    )
    return redirect(destino)


def _salvar_metas_modalidade_solicitante(request):
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('faturamento_medico:listar_exames_por_solicitante')

    solicitante = (request.POST.get('solicitante') or '').strip()
    if not solicitante or solicitante == SOLICITANTE_NAO_INFORMADO:
        messages.error(request, 'Solicitante inválido para definir metas.')
        redirect_qs = (request.POST.get('redirect_qs') or '').strip()
        url = reverse('faturamento_medico:listar_exames_por_solicitante')
        return redirect(f'{url}?{redirect_qs}' if redirect_qs else url)

    for codigo, _ in METAS_MODALIDADES_SOLICITANTE:
        bruto = (request.POST.get(f'meta_{codigo}') or '').strip()
        try:
            meta = max(0, int(bruto)) if bruto else 0
        except ValueError:
            meta = 0
        if meta > 0:
            MetaModalidadeSolicitante.objects.update_or_create(
                empresa_id=empresa_id,
                solicitante=solicitante,
                modalidade=codigo,
                defaults={'meta': meta},
            )
        else:
            MetaModalidadeSolicitante.objects.filter(
                empresa_id=empresa_id,
                solicitante=solicitante,
                modalidade=codigo,
            ).delete()

    messages.success(request, f'Metas atualizadas para {solicitante}.')
    redirect_qs = (request.POST.get('redirect_qs') or '').strip()
    url = reverse('faturamento_medico:listar_exames_por_solicitante')
    return redirect(f'{url}?{redirect_qs}' if redirect_qs else url)


def _novo_resumo_solicitante(codigos_modalidade, por_mes=False):
    resumo = {
        'total': 0,
        'valor': Decimal('0'),
        'modalidades': {codigo: 0 for codigo in codigos_modalidade},
        'outros': 0,
    }
    if por_mes:
        resumo['meses'] = defaultdict(lambda: _novo_resumo_solicitante(codigos_modalidade, por_mes=False))
    return resumo


def _acumular_modalidade_resumo(resumo, modalidade, valor, codigos_modalidade):
    try:
        resumo['valor'] += Decimal(str(valor or 0))
    except (InvalidOperation, ValueError, TypeError):
        pass
    resumo['total'] += 1
    cod_mod = _normalizar_codigo_modalidade(modalidade)
    if cod_mod in resumo['modalidades']:
        resumo['modalidades'][cod_mod] += 1
    else:
        resumo['outros'] += 1


def _badge_status_agendamento(status):
    texto = (status or '').strip() or '-'
    if texto == '-':
        return texto, 'secondary'
    if _eh_status_agendamento_cancelado(status):
        return texto, 'danger'
    norm = (
        texto.lower()
        .replace('ê', 'e')
        .replace('é', 'e')
        .replace('ç', 'c')
        .replace('ã', 'a')
    )
    if 'conclu' in norm or 'realiz' in norm:
        return texto, 'success'
    if 'confirm' in norm:
        return texto, 'primary'
    if 'aguard' in norm or 'pend' in norm or 'andamento' in norm:
        return texto, 'warning'
    return texto, 'secondary'


def _filtrar_por_status_agendamento(qs, status_sel):
    if not status_sel:
        return qs.exclude(_q_status_agendamento_cancelados())
    q_status = Q()
    for status in status_sel:
        if status == 'Não informado':
            q_status |= Q(status_agendamento__isnull=True) | Q(status_agendamento='')
        else:
            q_status |= Q(status_agendamento__iexact=status)
    return qs.filter(q_status) if q_status else qs


def _eh_status_agendamento_cancelado(status):
    if not status:
        return False
    normalizado = (
        str(status)
        .strip()
        .lower()
        .replace('ê', 'e')
        .replace('é', 'e')
        .replace('ç', 'c')
        .replace('ã', 'a')
    )
    return normalizado in {'cancelado', 'desistencia', 'deletado', 'delecao'}


def _parse_hora_minutos(valor):
    """Converte 'HH:MM' / 'H:MM' em minutos desde 00:00. Retorna None se inválido."""
    if valor is None:
        return None
    texto = str(valor).strip()
    if not texto:
        return None
    # Aceita "07:30 - 07:45" pegando só o primeiro horário
    if ' - ' in texto:
        texto = texto.split(' - ', 1)[0].strip()
    texto = texto.replace('.', ':')
    partes = texto.split(':')
    if len(partes) < 2:
        return None
    try:
        hora = int(partes[0])
        minuto = int(partes[1][:2])
    except (TypeError, ValueError):
        return None
    if hora < 0 or hora > 23 or minuto < 0 or minuto > 59:
        return None
    return hora * 60 + minuto


def _parse_data_filtro(valor) -> date | None:
    """
    Converte string de filtro em date (YYYY-MM-DD ou DD/MM/YYYY).
    Rejeita ano fora de 2000-2100. Corrige 0206-07-29 -> 2026-07-29
    (ano 206 no filtro liberava todo o historico desde 2023).
    """
    if isinstance(valor, datetime):
        valor = valor.date()
    if isinstance(valor, date):
        return valor if 2000 <= valor.year <= 2100 else None
    texto = (valor or '').strip()
    if not texto:
        return None
    # 0206-MM-DD (ano 206) -> 2026-MM-DD (digitos 0,2,0,6 -> 2,0,2,6)
    m = re.match(r'^0(\d)(\d)(\d)-(\d{2})-(\d{2})$', texto)
    if m:
        texto = f'2{m.group(2)}{m.group(1)}{m.group(3)}-{m.group(4)}-{m.group(5)}'
    for fmt in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y'):
        try:
            d = datetime.strptime(texto, fmt).date()
        except ValueError:
            continue
        if 2000 <= d.year <= 2100:
            return d
        return None
    return None


def _periodo_filtro_padrao(hoje: date | None = None) -> tuple[date, date]:
    hoje = hoje or date.today()
    ini = hoje.replace(day=1)
    proximo = hoje.replace(day=28) + timedelta(days=4)
    fim = proximo - timedelta(days=proximo.day)
    return ini, fim


def _periodo_ultimos_dias(hoje: date | None = None, dias: int = 15) -> tuple[date, date]:
    """Período inclusivo: últimos N dias (ex.: 15 = hoje e os 14 anteriores)."""
    hoje = hoje or date.today()
    if dias < 1:
        dias = 1
    return hoje - timedelta(days=dias - 1), hoje


def _montar_dias_regua(data_min: date, data_max: date) -> list[dict]:
    """Lista de dias para a régua visual do filtro."""
    if data_max < data_min:
        data_min, data_max = data_max, data_min
    dias = []
    d = data_min
    while d <= data_max:
        dias.append({
            'iso': d.isoformat(),
            'label': d.strftime('%d/%m'),
            'titulo': d.strftime('%d/%m/%Y'),
            'fim_semana': d.weekday() >= 5,
            'primeiro_mes': d.day == 1,
        })
        d += timedelta(days=1)
    return dias


def _intervalos_sobrepoem(ini_a, fim_a, ini_b, fim_b):
    if None in (ini_a, fim_a, ini_b, fim_b):
        return False
    if fim_a <= ini_a:
        fim_a = ini_a + 1
    if fim_b <= ini_b:
        fim_b = ini_b + 1
    return ini_a < fim_b and ini_b < fim_a


def _horario_slot(faturamento):
    ini = _parse_hora_minutos(faturamento.horario_inicio)
    fim = _parse_hora_minutos(faturamento.horario_fim)
    if ini is None and faturamento.horario:
        partes = str(faturamento.horario).split(' - ')
        if len(partes) >= 2:
            ini = _parse_hora_minutos(partes[0])
            fim = _parse_hora_minutos(partes[1])
        else:
            ini = _parse_hora_minutos(faturamento.horario)
    return ini, fim


def _ordenar_grid_cancelados(grid_linhas: list) -> list:
    """Data decrescente; no mesmo dia, horário da manhã para a tarde."""

    def _chave(linha):
        fat = linha.get('faturamento')
        data = getattr(fat, 'data', None) or date.min
        ini, _ = _horario_slot(fat) if fat is not None else (None, None)
        horario_ord = ini if ini is not None else 24 * 60
        paciente = (getattr(fat, 'nome', None) or '').strip().lower()
        procedimento = (linha.get('procedimento') or '').strip().lower()
        return (-data.toordinal(), horario_ord, paciente, procedimento)

    grid_linhas.sort(key=_chave)
    return grid_linhas


def _duracao_slot_minutos(ini, fim):
    if ini is None or fim is None:
        return 0
    if fim <= ini:
        return 0
    return int(fim - ini)


def _fmt_minutos_hhmm(total_minutos: int) -> str:
    total_minutos = max(0, int(total_minutos or 0))
    h, m = divmod(total_minutos, 60)
    if h and m:
        return f'{h}h {m:02d}min'
    if h:
        return f'{h}h'
    return f'{m} min'


def _chave_slot_paciente_maquina(linha: dict):
    """
    Agrupa por paciente + máquina + horário (não por exame).
    Vários exames do mesmo paciente no mesmo slot contam 1 vez.
    """
    fat = linha.get('faturamento')
    if not fat:
        return None
    ini, fim = _horario_slot(fat)
    paciente = (getattr(fat, 'nome', None) or '').strip().upper()
    maquina = (linha.get('maquina_codigo') or '').strip().upper()
    data = getattr(fat, 'data', None)
    if not paciente or not maquina or not data:
        return None
    if ini is None and fim is None:
        horario_txt = (
            f"{getattr(fat, 'horario_inicio', '') or ''} - "
            f"{getattr(fat, 'horario_fim', '') or ''}"
        ).strip(' -') or (getattr(fat, 'horario', None) or '').strip()
        if not horario_txt:
            return None
        return (data, paciente, maquina, horario_txt)
    return (data, paciente, maquina, ini, fim)


def _resumo_slots_por_situacao(grid_linhas: list, situacao: str) -> dict:
    """
    1 slot por (paciente, máquina, horário) na situação informada
    (MAQUINA_VAGA ou REUTILIZADA). Exames no mesmo slot não somam de novo.
    """
    slots = {}
    for linha in grid_linhas:
        if linha.get('situacao') != situacao:
            continue
        chave = _chave_slot_paciente_maquina(linha)
        if not chave:
            continue
        if chave in slots:
            slots[chave]['qtd_exames'] += 1
            continue
        fat = linha['faturamento']
        ini, fim = _horario_slot(fat)
        minutos = _duracao_slot_minutos(ini, fim)
        if getattr(fat, 'horario_inicio', None) or getattr(fat, 'horario_fim', None):
            horario_txt = f"{fat.horario_inicio or ''} - {fat.horario_fim or ''}".strip(' -')
        else:
            horario_txt = (fat.horario or '').strip()
        slots[chave] = {
            'data': fat.data,
            'paciente': fat.nome or '-',
            'maquina': linha.get('maquina') or '-',
            'maquina_codigo': linha.get('maquina_codigo') or '',
            'horario': horario_txt or '-',
            'minutos': minutos,
            'qtd_exames': 1,
            'reutilizado_por': (linha.get('reutilizado_por') or '-') if situacao == 'REUTILIZADA' else '-',
        }

    itens = sorted(
        slots.values(),
        key=lambda s: (s['data'] or date.min, s['maquina'], s['horario'], s['paciente']),
    )
    total_min = sum(s['minutos'] for s in itens)
    por_maquina = {}
    for s in itens:
        cod = s['maquina_codigo'] or s['maquina']
        bucket = por_maquina.setdefault(
            cod,
            {'maquina': s['maquina'], 'slots': 0, 'minutos': 0},
        )
        bucket['slots'] += 1
        bucket['minutos'] += s['minutos']

    por_maquina_lista = [
        {**v, 'minutos_fmt': _fmt_minutos_hhmm(v['minutos'])}
        for v in sorted(por_maquina.values(), key=lambda x: x['maquina'])
    ]

    return {
        'slots': itens,
        'total_slots': len(itens),
        'total_minutos': total_min,
        'total_fmt': _fmt_minutos_hhmm(total_min),
        'por_maquina': por_maquina_lista,
    }


def _resumo_maquinas_paradas(grid_linhas: list) -> dict:
    """
    Calcula slots únicos (paciente+máquina+horário) e agrega a exibição
    por dia + máquina: soma tempo parado e soma exames no slot.
    """
    base = _resumo_slots_por_situacao(grid_linhas, 'MAQUINA_VAGA')
    por_dia = {}
    for s in base['slots']:
        data = s.get('data')
        cod = s.get('maquina_codigo') or s.get('maquina') or ''
        chave = (data, cod)
        if chave not in por_dia:
            por_dia[chave] = {
                'data': data,
                'maquina': s.get('maquina') or '-',
                'maquina_codigo': cod,
                'minutos': 0,
                'qtd_exames': 0,
                'slots': 0,
            }
        por_dia[chave]['minutos'] += int(s.get('minutos') or 0)
        por_dia[chave]['qtd_exames'] += int(s.get('qtd_exames') or 0)
        por_dia[chave]['slots'] += 1

    por_dia_lista = sorted(
        por_dia.values(),
        key=lambda r: (r['data'] or date.min, r['maquina']),
    )
    for r in por_dia_lista:
        r['minutos_fmt'] = _fmt_minutos_hhmm(r['minutos'])

    # Totais por máquina a partir do mesmo recorte filtrado (dia+máquina)
    por_maquina = {}
    for r in por_dia_lista:
        cod = r['maquina_codigo'] or r['maquina']
        bucket = por_maquina.setdefault(
            cod,
            {'maquina': r['maquina'], 'maquina_codigo': cod, 'slots': 0, 'minutos': 0, 'qtd_exames': 0},
        )
        bucket['slots'] += r['slots']
        bucket['minutos'] += r['minutos']
        bucket['qtd_exames'] += r['qtd_exames']
    por_maquina_lista = [
        {**v, 'minutos_fmt': _fmt_minutos_hhmm(v['minutos'])}
        for v in sorted(por_maquina.values(), key=lambda x: x['maquina'])
    ]

    return {
        **base,
        'slots': por_dia_lista,  # tabela agregada dia + máquina (já filtrada)
        'slots_detalhe': base['slots'],
        'por_maquina': por_maquina_lista,
        'total_exames': sum(r['qtd_exames'] for r in por_dia_lista),
    }


def _resumo_horarios_reutilizados(grid_linhas: list) -> dict:
    """
    Horários reutilizados (respeita grid já filtrado):
    - Conta só exames que ocuparam o lugar
    - 1 slot = paciente + máquina + horário (vários exames no mesmo slot: 1 tempo)
    - Exibição agregada: dia + máquina (sem paciente)
    """
    slots = {}
    ids_uso_vistos = set()  # evita contar o mesmo agenda em várias linhas canceladas
    for linha in grid_linhas:
        if linha.get('situacao') != 'REUTILIZADA':
            continue
        maquina_nome = linha.get('maquina') or '-'
        maquina_cod = (linha.get('maquina_codigo') or '').strip().upper()
        for uso in linha.get('reutilizacoes') or []:
            fat_uso = uso.get('faturamento')
            id_uso = None
            if fat_uso is not None:
                ini, fim = _horario_slot(fat_uso)
                data = getattr(fat_uso, 'data', None) or uso.get('data')
                paciente = (getattr(fat_uso, 'nome', None) or uso.get('paciente') or '').strip()
                if getattr(fat_uso, 'horario_inicio', None) or getattr(fat_uso, 'horario_fim', None):
                    horario_txt = f"{fat_uso.horario_inicio or ''} - {fat_uso.horario_fim or ''}".strip(' -')
                else:
                    horario_txt = (getattr(fat_uso, 'horario', None) or uso.get('horario') or '').strip()
                minutos = _duracao_slot_minutos(ini, fim)
                id_uso = getattr(fat_uso, 'id', None) or uso.get('id')
            else:
                data = uso.get('data')
                paciente = (uso.get('paciente') or '').strip()
                horario_txt = (uso.get('horario') or '').strip()
                ini = _parse_hora_minutos(horario_txt.split(' - ')[0] if ' - ' in horario_txt else horario_txt)
                fim = _parse_hora_minutos(horario_txt.split(' - ')[1]) if ' - ' in horario_txt else None
                minutos = _duracao_slot_minutos(ini, fim)
                id_uso = uso.get('id')

            if id_uso is not None:
                if id_uso in ids_uso_vistos:
                    continue
                ids_uso_vistos.add(id_uso)

            paciente_key = paciente.upper()
            if not data or not paciente_key or not maquina_cod:
                continue
            if ini is not None or fim is not None:
                chave = (data, paciente_key, maquina_cod, ini, fim)
            else:
                if not horario_txt:
                    continue
                chave = (data, paciente_key, maquina_cod, horario_txt)

            if chave in slots:
                slots[chave]['qtd_exames'] += 1
                continue

            slots[chave] = {
                'data': data,
                'maquina': uso.get('maquina') or maquina_nome,
                'maquina_codigo': maquina_cod,
                'horario': horario_txt or '-',
                'minutos': minutos,
                'qtd_exames': 1,
            }

    detalhe = sorted(
        slots.values(),
        key=lambda s: (s['data'] or date.min, s['maquina'], s['horario']),
    )

    # Agrega por dia + máquina (exibição)
    por_dia = {}
    for s in detalhe:
        data = s.get('data')
        cod = s.get('maquina_codigo') or s.get('maquina') or ''
        chave = (data, cod)
        if chave not in por_dia:
            por_dia[chave] = {
                'data': data,
                'maquina': s.get('maquina') or '-',
                'maquina_codigo': cod,
                'minutos': 0,
                'qtd_exames': 0,
                'slots': 0,
            }
        por_dia[chave]['minutos'] += int(s.get('minutos') or 0)
        por_dia[chave]['qtd_exames'] += int(s.get('qtd_exames') or 0)
        por_dia[chave]['slots'] += 1

    por_dia_lista = sorted(
        por_dia.values(),
        key=lambda r: (r['data'] or date.min, r['maquina']),
    )
    for r in por_dia_lista:
        r['minutos_fmt'] = _fmt_minutos_hhmm(r['minutos'])

    por_maquina = {}
    for r in por_dia_lista:
        cod = r['maquina_codigo'] or r['maquina']
        bucket = por_maquina.setdefault(
            cod,
            {'maquina': r['maquina'], 'maquina_codigo': cod, 'slots': 0, 'minutos': 0, 'qtd_exames': 0},
        )
        bucket['slots'] += r['slots']
        bucket['minutos'] += r['minutos']
        bucket['qtd_exames'] += r['qtd_exames']

    total_min = sum(r['minutos'] for r in por_dia_lista)
    return {
        'slots': por_dia_lista,
        'slots_detalhe': detalhe,
        'total_slots': len(detalhe),
        'total_minutos': total_min,
        'total_fmt': _fmt_minutos_hhmm(total_min),
        'total_exames': sum(r['qtd_exames'] for r in por_dia_lista),
        'por_maquina': [
            {**v, 'minutos_fmt': _fmt_minutos_hhmm(v['minutos'])}
            for v in sorted(por_maquina.values(), key=lambda x: x['maquina'])
        ],
    }


# Modalidade → (chave da máquina, nome exibido)
# CR (RIS) e RX representam a mesma máquina de Raio X
MAQUINAS_POR_MODALIDADE = {
    'US': ('US', 'Máquina de Ultrassom'),
    'EG': ('EG', 'Máquina de Eletroencefalograma'),
    'MR': ('MR', 'Máquina de Ressonância'),
    'CT': ('CT', 'Máquina de Tomografia'),
    'RX': ('RX', 'Máquina de Raio X'),
    'CR': ('RX', 'Máquina de Raio X'),
    'MG': ('MG', 'Máquina de Mamografia'),
}


def _maquina_por_modalidade(modalidade):
    """Retorna (chave_maquina, nome_maquina) a partir do código de modalidade."""
    cod = (modalidade or '').strip().upper()
    if not cod or cod == '-':
        return None, 'Modalidade não informada'
    if cod in MAQUINAS_POR_MODALIDADE:
        return MAQUINAS_POR_MODALIDADE[cod]
    return cod, f'Máquina {cod}'


def _normalizar_texto_filtro(texto: str) -> str:
    t = unicodedata.normalize('NFKD', (texto or ''))
    t = ''.join(c for c in t if not unicodedata.combining(c))
    return re.sub(r'\s+', ' ', t.upper().strip())


def _resolver_codigos_maquina(valor: str) -> set[str]:
    """
    Resolve filtro de máquina por código (MR, US…) ou nome
    ('Máquina de Ressonância', 'ressonancia', etc.).
    """
    bruto = (valor or '').strip()
    if not bruto:
        return set()
    up = bruto.upper().strip()
    norm = _normalizar_texto_filtro(bruto)
    # Remove prefixo comum "MAQUINA DE/DA"
    norm_limpo = re.sub(r'^MAQUINA\s+(DE\s+|DA\s+)?', '', norm).strip()

    codigos: set[str] = set()
    # Código direto (MR, US, RX…)
    for chave, nome in MAQUINAS_POR_MODALIDADE.values():
        if up == chave or norm == chave:
            codigos.add(chave)
    if up in MAQUINAS_POR_MODALIDADE:
        chave, _ = MAQUINAS_POR_MODALIDADE[up]
        codigos.add(chave)
    if codigos:
        return codigos

    # Por nome / trecho do nome
    for chave, nome in dict(MAQUINAS_POR_MODALIDADE.values()).items():
        nome_n = _normalizar_texto_filtro(nome)
        nome_n_limpo = re.sub(r'^MAQUINA\s+(DE\s+|DA\s+)?', '', nome_n).strip()
        if (
            norm == nome_n
            or norm_limpo == nome_n_limpo
            or (norm_limpo and norm_limpo in nome_n)
            or (nome_n_limpo and nome_n_limpo in norm)
            or (norm_limpo and nome_n_limpo.startswith(norm_limpo))
            or (norm_limpo and norm_limpo in nome_n_limpo)
        ):
            codigos.add(chave)

    # Aliases frequentes
    aliases = {
        'RESSONANCIA': 'MR',
        'RM': 'MR',
        'MRI': 'MR',
        'ULTRASSOM': 'US',
        'ULTRA SOM': 'US',
        'TOMOGRAFIA': 'CT',
        'TOMO': 'CT',
        'RAIO X': 'RX',
        'RAIOX': 'RX',
        'RX': 'RX',
        'MAMOGRAFIA': 'MG',
        'MAMO': 'MG',
        'EEG': 'EG',
        'ELETROENCEFALOGRAMA': 'EG',
    }
    if norm_limpo in aliases:
        codigos.add(aliases[norm_limpo])
    for alias, chave in aliases.items():
        if alias in norm_limpo or norm_limpo in alias:
            codigos.add(chave)

    return codigos


def _parece_filtro_maquina(texto: str) -> bool:
    """True se o texto do campo paciente parece nome/código de máquina."""
    n = _normalizar_texto_filtro(texto)
    if not n:
        return False
    if n.startswith('MAQUINA'):
        return True
    if _resolver_codigos_maquina(texto):
        # Evita confundir nome de paciente curto com código US/MR isolado
        if len(n) <= 3 and n.isalpha():
            return n in {c for c, _ in MAQUINAS_POR_MODALIDADE.values()} | set(MAQUINAS_POR_MODALIDADE)
        return 'MAQUINA' in n or any(
            p in n for p in (
                'RESSON', 'ULTRA', 'TOMO', 'RAIO', 'MAMO', 'ELETRO', 'EEG',
            )
        )
    return False


def _chaves_maquina_do_faturamento(faturamento):
    """Conjunto de chaves de máquina presentes nos itens do faturamento."""
    chaves = set()
    for item in faturamento.itens_servico.all():
        chave, _ = _maquina_por_modalidade(item.modalidade)
        if chave:
            chaves.add(chave)
    return chaves


def _analisar_vaga_maquina(faturamento, modalidade, candidatos_ativos):
    """
    Verifica se o horário cancelado foi reutilizado na MESMA máquina (modalidade).
    US/EG/MR/CT/RX(CR)/MG.
    """
    ini, fim = _horario_slot(faturamento)
    local = (faturamento.local or '').strip().upper()
    chave_maquina, nome_maquina = _maquina_por_modalidade(modalidade)

    if not chave_maquina:
        return {
            'situacao': 'SEM_MODALIDADE',
            'situacao_css': 'secondary',
            'situacao_label': 'Sem modalidade',
            'maquina': nome_maquina,
            'maquina_codigo': '-',
            'reutilizado_por': '-',
            'reutilizacoes': [],
        }

    reutilizacoes = []

    for outro in candidatos_ativos:
        if outro.id == faturamento.id:
            continue
        if outro.data != faturamento.data:
            continue
        outro_local = (outro.local or '').strip().upper()
        if local and outro_local and local != outro_local:
            continue

        # Obrigatório: mesma máquina (modalidade)
        chaves_outro = _chaves_maquina_do_faturamento(outro)
        if chave_maquina not in chaves_outro:
            continue

        ini_o, fim_o = _horario_slot(outro)
        sobrepoe = _intervalos_sobrepoem(ini, fim, ini_o, fim_o)
        if not sobrepoe:
            h1 = (faturamento.horario or '').strip()
            h2 = (outro.horario or '').strip()
            if not h1 or not h2 or h1 != h2:
                continue

        procs = []
        mods_usadas = []
        for it in outro.itens_servico.all():
            chave_it, _ = _maquina_por_modalidade(it.modalidade)
            if chave_it == chave_maquina:
                if (it.servico or '').strip():
                    procs.append((it.servico or '').strip())
                if (it.modalidade or '').strip():
                    mods_usadas.append((it.modalidade or '').strip().upper())
        if not procs:
            procs = [(outro.servico or '-')]

        horario_txt = ''
        if outro.horario_inicio or outro.horario_fim:
            horario_txt = f"{outro.horario_inicio or ''} - {outro.horario_fim or ''}".strip(' -')
        else:
            horario_txt = (outro.horario or '').strip()

        reutilizacoes.append({
            'id': outro.id,
            'faturamento': outro,
            'paciente': outro.nome or '-',
            'status': outro.status_agendamento or '-',
            'horario': horario_txt or '-',
            'data': outro.data,
            'local': outro.local or '-',
            'convenio': outro.convenio or '-',
            'agendado_via': outro.agendado_via or '-',
            'procedimentos': ', '.join(procs),
            'modalidade': ', '.join(dict.fromkeys(mods_usadas)) or (modalidade or '-'),
            'maquina': nome_maquina,
        })

    base = {
        'maquina': nome_maquina,
        'maquina_codigo': chave_maquina,
    }

    if reutilizacoes:
        nomes = ', '.join(
            f"{r['paciente']} ({r['status']})" for r in reutilizacoes[:3]
        )
        if len(reutilizacoes) > 3:
            nomes += f' +{len(reutilizacoes) - 3}'
        return {
            **base,
            'situacao': 'REUTILIZADA',
            'situacao_css': 'success',
            'situacao_label': 'Horário reutilizado',
            'reutilizado_por': nomes,
            'reutilizacoes': reutilizacoes,
        }

    return {
        **base,
        'situacao': 'MAQUINA_VAGA',
        'situacao_css': 'warning',
        'situacao_label': 'Máquina vaga',
        'reutilizado_por': '-',
        'reutilizacoes': [],
    }


def _anexos_grid_faturamento(faturamento):
    """Dados de documentos anexados para a coluna de ações do grid."""
    docs = list(faturamento.documentos_anexados.all())
    payload = []
    for doc in docs:
        nome_arquivo = (doc.nome or '').strip()
        if not nome_arquivo and doc.arquivo:
            nome_arquivo = doc.arquivo.name.split('/')[-1]
        payload.append({
            'id': doc.pk,
            'nome': nome_arquivo or 'Documento',
            'ext': (doc.get_file_extension() or '').lstrip('.').lower(),
            'url': reverse('faturamento_medico:download_documento', args=[doc.pk]),
        })
    return {
        'qtd_anexos': len(docs),
        'anexos_json': json.dumps(payload, ensure_ascii=False),
    }


def _montar_nf_pagamento_grid(
    faturamento,
    notas_por_data,
    empresa_id,
    *,
    indice_export=None,
):
    from .convenio_nf_utils import convenio_mostra_nf_pagamento
    from .services.vincular_nota_solicitante import (
        notas_linha_para_json,
        resolver_notas_linha,
    )

    data_iso = faturamento.data.isoformat() if faturamento.data else ''
    if not convenio_mostra_nf_pagamento(faturamento.convenio):
        return {
            'exibir_nf_pagamento': False,
            'notas_vinculadas': [],
            'qtd_notas': 0,
            'notas_json': '',
            'data_iso': data_iso,
        }
    notas = resolver_notas_linha(
        notas_por_data,
        empresa_id,
        faturamento.nome or '',
        faturamento.data,
        faturamento.nota_fiscal,
        indice_export=indice_export,
    )
    return {
        'exibir_nf_pagamento': True,
        'notas_vinculadas': notas,
        'qtd_notas': len(notas),
        'notas_json': notas_linha_para_json(notas) if len(notas) > 1 else '',
        'data_iso': data_iso,
    }


def _nf_pagamento_linha_grid(
    faturamento,
    notas_por_data,
    empresa_id,
    nf_cache,
    *,
    mostrar_celula,
    indice_export=None,
):
    fat_id = faturamento.pk
    if fat_id not in nf_cache:
        nf_cache[fat_id] = _montar_nf_pagamento_grid(
            faturamento,
            notas_por_data,
            empresa_id,
            indice_export=indice_export,
        )
    dados = dict(nf_cache[fat_id])
    dados['mostrar_nf_celula'] = bool(dados.get('exibir_nf_pagamento') and mostrar_celula)
    return dados


def _nf_pagamento_linha_grid_placeholder(faturamento, *, mostrar_celula):
    """Célula NF vazia — vínculo automático só na página exibida (evita timeout na listagem)."""
    from .convenio_nf_utils import convenio_mostra_nf_pagamento

    data_iso = faturamento.data.isoformat() if faturamento.data else ''
    exibir = convenio_mostra_nf_pagamento(faturamento.convenio)
    return {
        'exibir_nf_pagamento': exibir,
        'notas_vinculadas': [],
        'qtd_notas': 0,
        'notas_json': '',
        'data_iso': data_iso,
        'mostrar_nf_celula': bool(exibir and mostrar_celula),
    }


def _enriquecer_nf_grid_pagina_ftlistar(grid_linhas, empresa_id):
    """Resolve NF/Pagamento só para as linhas da página atual."""
    if not empresa_id or not grid_linhas:
        return
    if not any(linha.get('mostrar_nf_celula') for linha in grid_linhas):
        return

    from .services.vincular_nota_solicitante import (
        carregar_notas_por_data,
        preparar_indice_vinculo_export,
    )

    datas = []
    for linha in grid_linhas:
        fat = linha.get('faturamento')
        if fat is not None and getattr(fat, 'data', None):
            datas.append(fat.data)
    if not datas:
        return
    di_nf, df_nf = min(datas), max(datas)
    try:
        notas_por_data = carregar_notas_por_data(empresa_id, di_nf, df_nf)
        indice_export = preparar_indice_vinculo_export(notas_por_data) if notas_por_data else None
    except Exception:
        logger.exception(
            'ftlistar enriquecer_nf falhou empresa=%s %s..%s',
            empresa_id,
            di_nf,
            df_nf,
        )
        return

    nf_cache: dict[int, dict] = {}
    for linha in grid_linhas:
        if not linha.get('mostrar_nf_celula'):
            continue
        fat = linha.get('faturamento')
        if fat is None:
            continue
        linha.update(
            _nf_pagamento_linha_grid(
                fat,
                notas_por_data,
                empresa_id,
                nf_cache,
                mostrar_celula=True,
                indice_export=indice_export,
            )
        )


def _tratar_falha_ftlistar(request, exc, *, empresa_id, logger=None):
    from django.db.utils import Error as DjangoDbError
    from django.db.utils import OperationalError, ProgrammingError

    try:
        from SaudeFinanceira.db_schema import capturar_erro_schema, mensagem_schema_desatualizado
    except ImportError:
        capturar_erro_schema = None
        mensagem_schema_desatualizado = None

    log = logger or logging.getLogger(__name__)
    log.exception('ftlistar empresa=%s', empresa_id)
    msg = None
    if capturar_erro_schema:
        msg = capturar_erro_schema(exc, contexto='listagem faturamento médico')
    if not msg and isinstance(exc, (ProgrammingError, OperationalError, DjangoDbError)):
        if mensagem_schema_desatualizado:
            msg = mensagem_schema_desatualizado('listagem faturamento médico')
        else:
            msg = (
                'O banco no servidor está desatualizado. '
                'Execute python manage.py migrate --noinput no Shell do Render.'
            )
    if not msg:
        msg = (
            'Não foi possível abrir a listagem de faturamento. '
            'Confira os logs do servidor ou tente novamente em instantes.'
        )
    messages.error(request, msg)
    try:
        return redirect('empresa:lista')
    except Exception:
        return HttpResponse(msg, status=503, content_type='text/plain; charset=utf-8')


@login_required
def listar_faturamentos(request):
    """Lista todos os faturamentos médicos com filtros"""
    if request.GET.get('limpar'):
        request.session.pop('faturamento_filters', None)
        request.session.pop('faturamento_ranking_exames', None)
        request.session.modified = True
        return redirect('faturamento_medico:ftlistar')

    _sanear_sessao_filtros_faturamento(request)

    # Filtro por exame saiu da listagem — URL antiga vai para o ranking
    if request.GET.getlist('exame'):
        filtros = _filtros_listagem_faturamento(request, use_session_fallback=True)
        qs = _query_ranking_exames(filtros, incluir_exames=True)
        url = reverse('faturamento_medico:ranking_exames')
        return redirect(f'{url}?{qs}' if qs else url)

    tem_filtros_url = _tem_filtros_na_query(request)
    if not tem_filtros_url:
        # Sempre canonicaliza a URL (sessão + mês corrente) — evita loop ?per_page= sem datas
        return redirect(_url_ftlistar_com_filtros_sessao(request))

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa para continuar.')
        return redirect('empresa:lista')

    try:
        from django.db.utils import OperationalError, ProgrammingError

        FaturamentoMedico.objects.filter(empresa_id=empresa_id).values('id')[:1].exists()
    except (ProgrammingError, OperationalError) as exc:
        return _tratar_falha_ftlistar(request, exc, empresa_id=empresa_id, logger=logger)

    try:
        return _render_listar_faturamentos(request, empresa_id=empresa_id, tem_filtros_url=tem_filtros_url)
    except Exception as exc:
        return _tratar_falha_ftlistar(request, exc, empresa_id=empresa_id, logger=logger)


def _render_listar_faturamentos(request, *, empresa_id, tem_filtros_url: bool):
    faturamentos = FaturamentoMedico.objects.filter(empresa_id=empresa_id).order_by('-data')

    filtros = _filtros_listagem_faturamento(request, use_session_fallback=not tem_filtros_url)
    faturamentos = _aplicar_filtros_faturamento_qs(faturamentos, filtros, empresa_id=empresa_id)
    nome = filtros['nome']
    guia = filtros['guia']
    anestesista = filtros['anestesista']
    status = filtros['status']
    status_conferencia = filtros['status_conferencia']
    lote = filtros['lote']
    data_inicio = filtros['data_inicio']
    data_fim = filtros['data_fim']
    convenios = filtros['convenios']
    codigo_relatorio = filtros['codigo_relatorio']
    modalidades_sel = filtros.get('modalidades') or []

    def _label_convenio_curto(nome, max_len=36):
        n = (nome or '').strip() or 'Não informado'
        if len(n) <= max_len:
            return n
        return n[: max_len - 1].rstrip() + '…'

    # Buscar convênios disponíveis para a empresa
    convenios_disponiveis = []
    if empresa_id:
        from servicos_medicos.models import Convenio
        convenios_disponiveis = list(Convenio.objects.filter(empresa_id=empresa_id).order_by('nome'))
        if not convenios_disponiveis:
            # Convênios padrão se nenhum for encontrado para a empresa
            convenios_padrao = [
                {'nome': 'CBSAUDE'},
                {'nome': 'PM'},
                {'nome': 'UNIMED'},
                {'nome': 'BRADESCO'},
                {'nome': 'GEAP'},
                {'nome': 'SAUDE CAIXA'},
                {'nome': 'POSTAL SAUDE'},
                {'nome': 'FUSEX'},
                {'nome': 'LIFE EMPRESARIAL'},
                {'nome': 'CASSI'},
                {'nome': 'GCARD'},
                {'nome': 'PERSONAL NET'},
            ]
            convenios_disponiveis = convenios_padrao

    # Buscar lotes disponíveis para a empresa
    lotes_disponiveis = []
    lotes_filtro = []
    if empresa_id:
        # Evita N+1 de aberto_para_adicionar() (2 queries por lote) na abertura da listagem
        lotes_disponiveis = list(
            Lote.objects.filter(empresa_id=empresa_id, baixado=False)
            .prefetch_related('linhas_extrato_pagamento')
            .order_by('-id')[:80]
        )
        lotes_filtro = list(
            Lote.objects.filter(empresa_id=empresa_id).order_by('-id')[:250]
        )
        # Inclui valores de lote vindos da importação RIS (texto livre)
        ids_lote = {str(l.id) for l in lotes_filtro}
        lotes_extras = (
            FaturamentoMedico.objects
            .filter(empresa_id=empresa_id)
            .exclude(Q(lote__isnull=True) | Q(lote=''))
            .values_list('lote', flat=True)
            .distinct()
        )
        for valor in lotes_extras:
            if valor and str(valor) not in ids_lote:
                lotes_filtro.append(type('LoteExtra', (), {
                    'id': valor,
                    'convenio': 'RIS/Outro',
                    'total_lote': None,
                })())

    # Grid pós-filtragem (modelo RIS): uma linha por procedimento
    _t_listar = time.perf_counter()

    faturamentos = list(
        faturamentos.prefetch_related('itens_servico', 'documentos_anexados')
    )
    logger.info(
        'ftlistar empresa=%s faturamentos=%s elapsed=%.2fs (apos queryset)',
        empresa_id,
        len(faturamentos),
        time.perf_counter() - _t_listar,
    )
    grid_linhas = []
    ids_lotes_int = ids_lotes_internos(empresa_id) if empresa_id else set()

    # Cache de preços da tabela por empresa/convênio (código e descrição)
    precos_por_codigo = set()
    precos_por_descricao = set()
    if empresa_id:
        from servicos_medicos.models import TabelaPreco
        tabelas = (
            TabelaPreco.objects
            .filter(empresa_id=empresa_id)
            .select_related('codigo_servico', 'convenio')
        )
        for t in tabelas:
            conv = (t.convenio.nome or '').strip().upper()
            cod = (t.codigo_servico.codigo or '').strip().upper()
            desc = (t.codigo_servico.servicos or '').strip().upper()
            if conv and cod:
                precos_por_codigo.add((conv, cod))
            if conv and desc:
                precos_por_descricao.add((conv, desc))

    def _tem_preco_tabela(faturamento, item):
        if not item:
            return False
        valor = item.total if item.total is not None else item.valor
        if valor is None or valor == 0:
            return False
        conv = (faturamento.convenio or '').strip().upper()
        if not conv:
            return False
        cod = (item.codigo_servico or '').strip().upper()
        if cod and (conv, cod) in precos_por_codigo:
            return True
        desc = (item.servico or '').strip().upper()
        if desc and (conv, desc) in precos_por_descricao:
            return True
        # Sem código/descrição na tabela do convênio
        if not precos_por_codigo and not precos_por_descricao:
            # Sem tabela cadastrada: considera falta de preço
            return False
        return False

    def _modalidade_item(faturamento, item=None):
        return _modalidade_faturamento_item(faturamento, item)

    # NFs do período inteiro carregadas uma única vez (recarregar por linha estourava o timeout)
    from faturamento_medico.services.vincular_nota_solicitante import (
        carregar_notas_por_data,
        valor_nf_faturamento_grade,
    )

    notas_periodo = {}
    datas_fat = [f.data for f in faturamentos if f.data]
    if empresa_id and datas_fat:
        try:
            notas_periodo = carregar_notas_por_data(empresa_id, min(datas_fat), max(datas_fat))
        except Exception:
            logger.exception('ftlistar carregar notas falhou empresa=%s', empresa_id)

    for faturamento in faturamentos:
        itens = list(faturamento.itens_servico.all())
        tem_lote_interno = faturamento_tem_lote_interno(
            faturamento, ids_internos=ids_lotes_int
        )
        elegivel_lote = faturamento_elegivel_lote(
            faturamento, ids_internos=ids_lotes_int, itens=itens
        )
        if not itens:
            status_label, status_css = _status_linha_faturamento(
                faturamento, ids_internos=ids_lotes_int
            )
            if not _status_conferencia_linha_aceita(status_label, status_conferencia):
                continue
            mod_linha = _modalidade_item(faturamento)
            if not _modalidade_permitida(mod_linha, modalidades_sel):
                continue
            grid_linhas.append({
                'faturamento': faturamento,
                'item': None,
                'paciente': faturamento.nome or '-',
                'medico_solicitante': (faturamento.medico_solicitante or '').strip() or '-',
                'nome_associado': faturamento.nome_associado or faturamento.nome or '-',
                'procedimento': faturamento.servico or '-',
                'modalidade': mod_linha,
                'com_contraste': 'contraste' in (faturamento.servico or '').lower(),
                'valor': faturamento.total or 0,
                'valor_fmt': _moeda_br(faturamento.total or 0),
                'conferido': False,
                'status_conferencia': status_label,
                'status_conferencia_css': status_css,
                'mostrar_selecao_lote': True,
                'tem_lote_interno': tem_lote_interno,
                'elegivel_lote': elegivel_lote,
                **_lote_protocolo_faturamento_grid(faturamento, ids_lotes_int),
                **_nota_lote_linha_grid(faturamento, ids_lotes_int),
                **_anexos_grid_faturamento(faturamento),
                **_nf_pagamento_linha_grid_placeholder(faturamento, mostrar_celula=True),
            })
            continue
        itens_filtrados = []
        for item in itens:
            status_label, status_css = _status_linha_faturamento(
                faturamento, item, ids_internos=ids_lotes_int
            )
            if not _status_conferencia_linha_aceita(status_label, status_conferencia):
                continue
            mod_item = _modalidade_item(faturamento, item)
            if not _modalidade_permitida(mod_item, modalidades_sel):
                continue
            itens_filtrados.append((item, status_label, status_css, mod_item))
        vp_map_ft: dict[int, Decimal] = {}
        if itens_filtrados:
            from decimal import Decimal

            from faturamento_medico.services.valor_pago_exibicao import (
                mapear_valor_pago_itens_grade,
            )

            only_items = [row[0] for row in itens_filtrados]
            nf_val = None
            try:
                nf_val = valor_nf_faturamento_grade(empresa_id, faturamento, notas_periodo)
            except Exception:
                nf_val = None
            vp_map_ft = mapear_valor_pago_itens_grade(only_items, nf_val)
        for idx, (item, status_label, status_css, mod_item) in enumerate(itens_filtrados):
            valor_item = item.total if item.total is not None else (item.valor or 0)
            valor_pago_item = vp_map_ft.get(item.pk) if item.pk else None
            if valor_pago_item is None:
                valor_pago_item = _valor_pago_item_grid(item, valor_item)
            grid_linhas.append({
                'faturamento': faturamento,
                'item': item,
                'paciente': faturamento.nome or '-',
                'medico_solicitante': (faturamento.medico_solicitante or '').strip() or '-',
                'nome_associado': faturamento.nome_associado or faturamento.nome or '-',
                'procedimento': item.servico or '-',
                'modalidade': mod_item,
                'com_contraste': item.com_contraste,
                'valor': valor_item,
                'valor_fmt': _moeda_br(valor_item),
                'valor_pago': valor_pago_item,
                'valor_pago_fmt': _moeda_br(valor_pago_item) if valor_pago_item is not None else '',
                'valor_pago_exibir': valor_pago_item is not None,
                'conferido': item.conferido,
                'status_conferencia': status_label,
                'status_conferencia_css': status_css,
                'mostrar_selecao_lote': idx == 0,
                'tem_lote_interno': tem_lote_interno,
                'elegivel_lote': elegivel_lote,
                **_lote_protocolo_faturamento_grid(faturamento, ids_lotes_int),
                **_nota_lote_linha_grid(faturamento, ids_lotes_int),
                **_anexos_grid_faturamento(faturamento),
                **_nf_pagamento_linha_grid_placeholder(
                    faturamento, mostrar_celula=(idx == 0),
                ),
            })

    logger.info(
        'ftlistar empresa=%s grid_linhas=%s elapsed=%.2fs (apos montar grade)',
        empresa_id,
        len(grid_linhas),
        time.perf_counter() - _t_listar,
    )

    # Resumo por modalidade (conforme filtros / grid de procedimentos)
    MODALIDADES_RESUMO = [
        ('US', 'QUANTIDADE DE ULTRASSONOGRAFIA'),
        ('CT', 'QUANTIDADE DE TOMOGRAFIA'),
        ('MG', 'QUANTIDADE DE MAMOGRAFIA'),
        ('CR', 'QUANTIDADE DE RAIO X'),
        ('MR', 'QUANTIDADE DE RESSONÂNCIA'),
        ('EG', 'QUANTIDADE DE ELETROENCEFALOGRAMA'),
        ('EC', 'QUANTIDADE DE ELETROCARDIOGRAMA'),
    ]
    contagem_modalidade = {codigo: 0 for codigo, _ in MODALIDADES_RESUMO}
    resumo_quantidade_total = 0
    for linha in grid_linhas:
        resumo_quantidade_total += 1
        codigo_mod = (linha.get('modalidade') or '').strip().upper()
        # CR e RX contam juntos como Raio X
        if codigo_mod == 'RX':
            codigo_mod = 'CR'
        if codigo_mod in contagem_modalidade:
            contagem_modalidade[codigo_mod] += 1

    resumo_modalidades = [
        {
            'codigo': codigo,
            'label': label,
            'quantidade': contagem_modalidade[codigo],
        }
        for codigo, label in MODALIDADES_RESUMO
    ]

    totais_grid = _stats_de_grid_linhas(grid_linhas)
    stats_convenio = totais_grid['stats_convenio']
    stats_anestesista = totais_grid['stats_anestesista']
    valor_total = totais_grid['valor_total']
    resumo_valor_total = valor_total
    total_faturamentos = totais_grid['total_faturamentos']

    grafico_convenio_labels = [_label_convenio_curto(s.get('convenio')) for s in stats_convenio]
    grafico_convenio_keys = [(s.get('convenio') or '').strip() or 'Não informado' for s in stats_convenio]
    grafico_convenio_valores = [float(s.get('total_valor') or 0) for s in stats_convenio]
    grafico_convenio_qtde = [int(s.get('quantidade') or 0) for s in stats_convenio]

    MODALIDADES_LABEL_CURTO = {
        'US': 'Ultrassonografia',
        'CT': 'Tomografia',
        'MG': 'Mamografia',
        'CR': 'Raio X',
        'MR': 'Ressonância',
        'EG': 'EEG',
        'EC': 'ECG',
    }
    grafico_modalidade_labels = [
        MODALIDADES_LABEL_CURTO.get(m['codigo'], m['codigo']) for m in resumo_modalidades
    ]
    grafico_modalidade_valores = [m['quantidade'] for m in resumo_modalidades]

    # Gráfico por procedimento (top 8 + Outros)
    contagem_procedimento = defaultdict(int)
    for linha in grid_linhas:
        nome_proc = (linha.get('procedimento') or '').strip() or 'Não informado'
        contagem_procedimento[nome_proc] += 1
    procedimentos_ordenados = sorted(
        contagem_procedimento.items(), key=lambda x: (-x[1], x[0].lower())
    )
    TOP_PROCEDIMENTOS = 8

    def _label_proc_curto(nome, max_len=42):
        n = (nome or '').strip()
        if len(n) <= max_len:
            return n
        return n[: max_len - 1].rstrip() + '…'

    if len(procedimentos_ordenados) <= TOP_PROCEDIMENTOS:
        grafico_procedimento_labels = [_label_proc_curto(n) for n, _ in procedimentos_ordenados]
        grafico_procedimento_valores = [q for _, q in procedimentos_ordenados]
    else:
        top = procedimentos_ordenados[:TOP_PROCEDIMENTOS]
        resto = sum(q for _, q in procedimentos_ordenados[TOP_PROCEDIMENTOS:])
        grafico_procedimento_labels = [_label_proc_curto(n) for n, _ in top] + ['Outros']
        grafico_procedimento_valores = [q for _, q in top] + [resto]

    # Detalhe por convênio (modalidade + procedimento) para drill-down nos gráficos
    MOD_CODIGO_LABEL = dict(MODALIDADES_LABEL_CURTO)
    por_convenio_mod = defaultdict(lambda: defaultdict(int))
    por_convenio_proc = defaultdict(lambda: defaultdict(int))
    for linha in grid_linhas:
        fat = linha.get('faturamento')
        conv = ((getattr(fat, 'convenio', None) if fat else None) or '').strip() or 'Não informado'
        codigo_mod = (linha.get('modalidade') or '').strip().upper()
        if codigo_mod == 'RX':
            codigo_mod = 'CR'
        label_mod = MOD_CODIGO_LABEL.get(codigo_mod, codigo_mod if codigo_mod and codigo_mod != '-' else 'Outros')
        por_convenio_mod[conv][label_mod] += 1
        nome_proc = (linha.get('procedimento') or '').strip() or 'Não informado'
        por_convenio_proc[conv][nome_proc] += 1

    detalhe_convenio = {}
    for conv in set(list(por_convenio_mod.keys()) + list(por_convenio_proc.keys())):
        mods = sorted(por_convenio_mod[conv].items(), key=lambda x: (-x[1], x[0]))
        procs = sorted(por_convenio_proc[conv].items(), key=lambda x: (-x[1], x[0].lower()))
        if len(procs) > TOP_PROCEDIMENTOS:
            top_p = procs[:TOP_PROCEDIMENTOS]
            resto_p = sum(q for _, q in procs[TOP_PROCEDIMENTOS:])
            proc_labels = [_label_proc_curto(n) for n, _ in top_p] + ['Outros']
            proc_vals = [q for _, q in top_p] + [resto_p]
        else:
            proc_labels = [_label_proc_curto(n) for n, _ in procs]
            proc_vals = [q for _, q in procs]
        detalhe_convenio[conv] = {
            'modalidade': {
                'labels': [n for n, _ in mods],
                'valores': [q for _, q in mods],
            },
            'procedimento': {
                'labels': proc_labels,
                'valores': proc_vals,
            },
        }

    # Paginação da tabela (resumo/gráficos usam a lista completa)
    PER_PAGE_OPCOES = (25, 100, 250, 500, 1000)
    try:
        per_page = int(request.GET.get('per_page') or 25)
    except (TypeError, ValueError):
        per_page = 25
    if per_page not in PER_PAGE_OPCOES:
        per_page = 25
    grid_total = len(grid_linhas)
    paginator = Paginator(grid_linhas, per_page)
    page_obj = paginator.get_page(request.GET.get('page') or 1)
    grid_linhas = list(page_obj.object_list)
    _t_nf = time.perf_counter()
    _enriquecer_nf_grid_pagina_ftlistar(grid_linhas, empresa_id)
    logger.info(
        'ftlistar empresa=%s nf_pagina=%s elapsed=%.2fs',
        empresa_id,
        len(grid_linhas),
        time.perf_counter() - _t_nf,
    )

    # Armazenar filtros na sessão (preserva ao voltar de edição / gerar lote / menu)
    _salvar_filtros_listagem_sessao(request, filtros, per_page=per_page)

    context = {
        'faturamentos': faturamentos,
        'grid_linhas': grid_linhas,
        'grid_total': grid_total,
        'page_obj': page_obj,
        'per_page': per_page,
        'per_page_opcoes': PER_PAGE_OPCOES,
        'total_faturamentos': total_faturamentos,
        'valor_total': valor_total,
        'valor_total_fmt': _moeda_br(valor_total),
        'resumo_modalidades': resumo_modalidades,
        'resumo_quantidade_total': resumo_quantidade_total,
        'resumo_valor_total': resumo_valor_total,
        'resumo_valor_total_fmt': _moeda_br(resumo_valor_total),
        'grafico_modalidade_labels': json.dumps(grafico_modalidade_labels, ensure_ascii=False),
        'grafico_modalidade_valores': json.dumps(grafico_modalidade_valores),
        'grafico_procedimento_labels': json.dumps(grafico_procedimento_labels, ensure_ascii=False),
        'grafico_procedimento_valores': json.dumps(grafico_procedimento_valores),
        'grafico_convenio_labels': json.dumps(grafico_convenio_labels, ensure_ascii=False),
        'grafico_convenio_keys': json.dumps(grafico_convenio_keys, ensure_ascii=False),
        'grafico_convenio_valores': json.dumps(grafico_convenio_valores),
        'grafico_convenio_qtde': json.dumps(grafico_convenio_qtde),
        'detalhe_convenio': json.dumps(detalhe_convenio, ensure_ascii=False),
        'status_conferencia_choices': ItemServico.STATUS_CONFERENCIA_CHOICES,
        'status_faturamento_choices': FaturamentoMedico.FATURAMENTO_STATUS_CHOICES,
        'stats_convenio': stats_convenio,
        'stats_anestesista': stats_anestesista,
        'convenios_disponiveis': convenios_disponiveis,
        'lotes_disponiveis': lotes_disponiveis,
        'lotes_filtro': lotes_filtro,
        'filtros': {
            'nome': nome,
            'guia': guia,
            'anestesista': anestesista,
            'status': status,
            'status_conferencia': status_conferencia,
            'lote': lote,
            'data_inicio': data_inicio,
            'data_fim': data_fim,
            'convenio': convenios,
            'codigo_relatorio': codigo_relatorio,
            'modalidade': modalidades_sel,
            'per_page': str(per_page),
        },
        'modalidades_opcoes': MODALIDADES_SOLICITANTE,
        'export_query_string': _query_export_faturamento(filtros),
        'relatorio_sedacao_query_string': _query_relatorio_sedacao(filtros),
        'listagem_query_string': _query_listagem_faturamento(filtros, per_page=per_page),
        'ranking_exames_query_string': _query_ranking_exames(filtros, incluir_exames=False),
    }

    return render(request, 'faturamento_medico/listar.html', context)


@login_required
def ranking_exames_faturamento(request):
    """Ranking de procedimentos e valores por convênio (mesmos filtros da listagem)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa para continuar.')
        return redirect('faturamento_medico:ftlistar')

    from empresa.models import Empresa
    from faturamento_medico.ranking_exames import montar_ranking_exames_qs

    empresa = get_object_or_404(Empresa, pk=empresa_id)
    if request.GET.get('limpar'):
        request.session.pop('faturamento_ranking_exames', None)
        request.session.modified = True
        return redirect('faturamento_medico:ranking_exames')

    tem_filtros_url = _tem_filtros_ranking_na_query(request)
    if not tem_filtros_url:
        sess_list = request.session.get('faturamento_filters') or {}
        sess_rank = request.session.get('faturamento_ranking_exames') or {}
        if sess_list or sess_rank:
            merged = {**sess_list, **sess_rank}
            qs_redirect = _query_ranking_exames(
                {
                    'nome': merged.get('nome') or '',
                    'guia': merged.get('guia') or '',
                    'anestesista': merged.get('anestesista') or '',
                    'status': merged.get('status') or '',
                    'status_conferencia': merged.get('status_conferencia') or [],
                    'lote': merged.get('lote') or '',
                    'data_inicio': merged.get('data_inicio') or '',
                    'data_fim': merged.get('data_fim') or '',
                    'codigo_relatorio': merged.get('codigo_relatorio') or '',
                    'convenios': merged.get('convenio') or merged.get('convenios') or [],
                    'exames': merged.get('exame') or merged.get('exames') or [],
                    'modalidades': merged.get('modalidade') or merged.get('modalidades') or [],
                },
                incluir_exames=True,
            )
            url = reverse('faturamento_medico:ranking_exames')
            return redirect(f'{url}?{qs_redirect}' if qs_redirect else url)

    filtros = _filtros_listagem_faturamento(request, use_session_fallback=False)
    if 'modalidade' in request.GET:
        modalidades_filtro = _parse_modalidades_filtro(request)
    else:
        modalidades_filtro = []
    filtros['modalidades'] = modalidades_filtro

    if tem_filtros_url:
        request.session['faturamento_ranking_exames'] = {
            'exame': filtros.get('exames') or [],
            'modalidade': modalidades_filtro,
            'data_inicio': filtros.get('data_inicio') or '',
            'data_fim': filtros.get('data_fim') or '',
            'convenio': filtros.get('convenios') or [],
        }
        request.session.modified = True

    from servicos_medicos.models import Convenio

    convenios_disponiveis = list(Convenio.objects.filter(empresa_id=empresa_id).order_by('nome'))
    exames_disponiveis = _exames_disponiveis_empresa(empresa_id)

    qs = FaturamentoMedico.objects.filter(empresa_id=empresa_id).order_by('-data')
    qs = _aplicar_filtros_faturamento_qs(
        qs, filtros, empresa_id=empresa_id, aplicar_exames=True,
    )
    dados = montar_ranking_exames_qs(
        qs,
        exames_filtro=filtros.get('exames'),
        modalidades_filtro=modalidades_filtro,
    )

    def _periodo_label(di: str, df: str) -> str:
        try:
            a = datetime.strptime(di, '%Y-%m-%d').strftime('%d/%m/%Y') if di else '—'
            b = datetime.strptime(df, '%Y-%m-%d').strftime('%d/%m/%Y') if df else '—'
            return f'{a} a {b}'
        except ValueError:
            return f'{di or "—"} a {df or "—"}'

    context = {
        'empresa': empresa,
        'filtros': filtros,
        'periodo_label': _periodo_label(
            filtros.get('data_inicio') or '',
            filtros.get('data_fim') or '',
        ),
        'exames_filtro': filtros.get('exames') or [],
        'modalidades_filtro': modalidades_filtro,
        'modalidades_opcoes': MODALIDADES_SOLICITANTE,
        'convenios_disponiveis': convenios_disponiveis,
        'exames_disponiveis': exames_disponiveis,
        'listagem_query_string': _query_export_faturamento(filtros),
        'ranking_query_string': _query_ranking_exames(filtros, incluir_exames=True),
        **dados,
    }
    return render(request, 'faturamento_medico/ranking_exames.html', context)


def listar_cancelados(request):
    """Lista procedimentos com status Cancelado, Desistência ou Deletado."""
    empresa_id = request.session.get('empresa_id')
    if empresa_id:
        faturamentos = FaturamentoMedico.objects.filter(empresa_id=empresa_id).order_by('-data', 'nome')
    else:
        faturamentos = FaturamentoMedico.objects.all().order_by('-data', 'nome')

    faturamentos = faturamentos.filter(_q_status_agendamento_cancelados())

    nome = (request.GET.get('nome') or '').strip()
    convenios = request.GET.getlist('convenio')
    status_agendamento = request.GET.get('status_agendamento')
    situacao_vaga = (request.GET.get('situacao_vaga') or '').strip()
    maquina_raw = (request.GET.get('maquina') or '').strip()

    # Campo "Paciente" preenchido com nome de máquina (erro comum) → usa como filtro de máquina
    if nome and not maquina_raw and _parece_filtro_maquina(nome):
        maquina_raw = nome
        nome = ''

    codigos_maquina = _resolver_codigos_maquina(maquina_raw)
    # Código canônico para o <select> (primeiro do conjunto)
    maquina = next(iter(sorted(codigos_maquina)), '') if codigos_maquina else ''

    hoje = date.today()
    dias_regua_qtd = 15
    regua_ini, regua_fim = _periodo_ultimos_dias(hoje, dias_regua_qtd)
    di_padrao, df_padrao = regua_ini, regua_fim
    di = _parse_data_filtro(request.GET.get('data_inicio'))
    df = _parse_data_filtro(request.GET.get('data_fim'))
    if di is None:
        di = di_padrao
    if df is None:
        df = df_padrao
    if di > df:
        di, df = df, di
    if di < regua_ini:
        di = regua_ini
    if df > regua_fim:
        df = regua_fim
    if di > df:
        di, df = df, di
    data_inicio = di.isoformat()
    data_fim = df.isoformat()

    if nome:
        faturamentos = faturamentos.filter(Q(nome__icontains=nome))
    # Sempre aplica período (date objects — evita ano 0206 / string inválida)
    faturamentos = faturamentos.filter(data__gte=di, data__lte=df)
    if convenios:
        q_objects = Q()
        for conv in convenios:
            if conv:
                q_objects |= _q_convenio_filtro(conv)
        faturamentos = faturamentos.filter(q_objects)
    if status_agendamento:
        faturamentos = faturamentos.filter(status_agendamento__iexact=status_agendamento)

    faturamentos = list(faturamentos.prefetch_related('itens_servico'))

    # Candidatos ativos no mesmo período (outros status) para checar reuso do horário
    datas = {f.data for f in faturamentos if f.data}
    ativos_qs = FaturamentoMedico.objects.none()
    if datas:
        ativos_qs = (
            FaturamentoMedico.objects
            .filter(data__in=datas)
            .exclude(_q_status_agendamento_cancelados())
            .prefetch_related('itens_servico')
        )
        if empresa_id:
            ativos_qs = ativos_qs.filter(empresa_id=empresa_id)
    ativos_por_data = {}
    for ativo in ativos_qs:
        ativos_por_data.setdefault(ativo.data, []).append(ativo)

    def _passa_filtro_maquina(analise: dict) -> bool:
        if not codigos_maquina:
            return True
        return (analise.get('maquina_codigo') or '').strip().upper() in codigos_maquina

    grid_linhas = []
    for faturamento in faturamentos:
        candidatos = ativos_por_data.get(faturamento.data, [])
        itens = list(faturamento.itens_servico.all())
        if not itens:
            analise = _analisar_vaga_maquina(faturamento, '-', candidatos)
            if situacao_vaga and analise['situacao'] != situacao_vaga:
                continue
            if not _passa_filtro_maquina(analise):
                continue
            grid_linhas.append({
                'faturamento': faturamento,
                'procedimento': faturamento.servico or '-',
                'modalidade': '-',
                'valor': faturamento.total or 0,
                'valor_fmt': _moeda_br(faturamento.total or 0),
                **analise,
            })
            continue
        for item in itens:
            modalidade = item.modalidade or '-'
            analise = _analisar_vaga_maquina(faturamento, modalidade, candidatos)
            if situacao_vaga and analise['situacao'] != situacao_vaga:
                continue
            if not _passa_filtro_maquina(analise):
                continue
            valor_item = item.total if item.total is not None else (item.valor or 0)
            grid_linhas.append({
                'faturamento': faturamento,
                'procedimento': item.servico or '-',
                'modalidade': modalidade,
                'valor': valor_item,
                'valor_fmt': _moeda_br(valor_item),
                **analise,
            })

    # Resumos só com linhas já filtradas (período, convênio, status, máquina, vaga…)
    resumo_parada = _resumo_maquinas_paradas(grid_linhas)
    resumo_reutilizado = _resumo_horarios_reutilizados(grid_linhas)

    # Marca na grade: vaga = 1º exame do slot cancelado; reutilizado = exames que ocuparam o lugar
    vistos_slot = set()
    vistos_uso = set()
    for linha in grid_linhas:
        situacao = linha.get('situacao')
        linha['slot_unico'] = False
        linha['minutos_slot'] = 0
        linha['minutos_slot_fmt'] = ''
        if situacao == 'MAQUINA_VAGA':
            chave = _chave_slot_paciente_maquina(linha)
            if not chave or chave in vistos_slot:
                continue
            vistos_slot.add(chave)
            fat = linha['faturamento']
            ini, fim = _horario_slot(fat)
            linha['slot_unico'] = True
            linha['minutos_slot'] = _duracao_slot_minutos(ini, fim)
            linha['minutos_slot_fmt'] = _fmt_minutos_hhmm(linha['minutos_slot'])
            linha['minutos_parada'] = linha['minutos_slot']
            linha['minutos_parada_fmt'] = linha['minutos_slot_fmt']
            continue
        if situacao != 'REUTILIZADA':
            continue
        # Só marca tempo com base nos exames que usaram o horário (não nos cancelados)
        minutos_novos = 0
        for uso in linha.get('reutilizacoes') or []:
            id_uso = uso.get('id')
            if id_uso is None or id_uso in vistos_uso:
                continue
            vistos_uso.add(id_uso)
            fat_uso = uso.get('faturamento')
            if fat_uso is not None:
                ini, fim = _horario_slot(fat_uso)
            else:
                ht = (uso.get('horario') or '').strip()
                ini = _parse_hora_minutos(ht.split(' - ')[0] if ' - ' in ht else ht)
                fim = _parse_hora_minutos(ht.split(' - ')[1]) if ' - ' in ht else None
            minutos_novos += _duracao_slot_minutos(ini, fim)
        if minutos_novos > 0:
            linha['slot_unico'] = True
            linha['minutos_slot'] = minutos_novos
            linha['minutos_slot_fmt'] = _fmt_minutos_hhmm(minutos_novos)

    grid_linhas = _ordenar_grid_cancelados(grid_linhas)

    convenios_disponiveis = []
    if empresa_id:
        from servicos_medicos.models import Convenio
        convenios_disponiveis = list(Convenio.objects.filter(empresa_id=empresa_id).order_by('nome'))

    # Opções de máquina: mapa fixo + códigos presentes no resultado filtrado
    maquinas_opcoes = []
    vistos = set()
    for chave, nome_maq in MAQUINAS_POR_MODALIDADE.values():
        if chave not in vistos:
            vistos.add(chave)
            maquinas_opcoes.append({'codigo': chave, 'nome': nome_maq})
    for linha in grid_linhas:
        cod = (linha.get('maquina_codigo') or '').strip().upper()
        if not cod or cod in vistos:
            continue
        vistos.add(cod)
        maquinas_opcoes.append({
            'codigo': cod,
            'nome': linha.get('maquina') or f'Máquina {cod}',
        })
    maquinas_opcoes.sort(key=lambda m: m['nome'])

    # Querystring limpa para badges (evita datas duplicadas/corrompidas na URL)
    params_filtro = {
        'data_inicio': data_inicio,
        'data_fim': data_fim,
    }
    if nome:
        params_filtro['nome'] = nome
    if status_agendamento:
        params_filtro['status_agendamento'] = status_agendamento
    if situacao_vaga:
        params_filtro['situacao_vaga'] = situacao_vaga
    convenios_sel = [c for c in convenios if c]
    if convenios_sel:
        params_filtro['convenio'] = convenios_sel
    qs_sem_maquina = urlencode(params_filtro, doseq=True)

    partes_filtro = [
        f'{di.strftime("%d/%m/%Y")} → {df.strftime("%d/%m/%Y")}',
    ]
    if nome:
        partes_filtro.append(f'paciente: {nome}')
    if status_agendamento:
        partes_filtro.append(f'status: {status_agendamento}')
    if maquina:
        nome_m = next((m['nome'] for m in maquinas_opcoes if m['codigo'] == maquina), maquina)
        partes_filtro.append(f'máquina: {nome_m}')
    if situacao_vaga == 'MAQUINA_VAGA':
        partes_filtro.append('só máquina vaga')
    elif situacao_vaga == 'REUTILIZADA':
        partes_filtro.append('só horário reutilizado')
    if convenios_sel:
        if len(convenios_sel) <= 2:
            partes_filtro.append('convênio: ' + ', '.join(convenios_sel))
        else:
            partes_filtro.append(f'{len(convenios_sel)} convênios')
    filtros_rotulo = ' · '.join(partes_filtro)

    context = {
        'grid_linhas': grid_linhas,
        'total_procedimentos': len(grid_linhas),
        'total_maquina_vaga': resumo_parada['total_slots'],
        'total_reutilizadas': resumo_reutilizado['total_slots'],
        'resumo_parada': resumo_parada,
        'resumo_reutilizado': resumo_reutilizado,
        'valor_total': sum((linha['valor'] or 0) for linha in grid_linhas),
        'valor_total_fmt': _moeda_br(sum((linha['valor'] or 0) for linha in grid_linhas)),
        'convenios_disponiveis': convenios_disponiveis,
        'status_opcoes': ['Cancelado', 'Desistência', 'Deletado'],
        'maquinas_opcoes': maquinas_opcoes,
        'qs_sem_maquina': qs_sem_maquina,
        'filtros_rotulo': filtros_rotulo,
        'filtros': {
            'nome': nome,
            'data_inicio': data_inicio,
            'data_fim': data_fim,
            'convenio': convenios,
            'status_agendamento': status_agendamento or '',
            'situacao_vaga': situacao_vaga,
            'maquina': maquina,
        },
        'dias_regua': _montar_dias_regua(regua_ini, regua_fim),
        'regua_min': regua_ini.isoformat(),
        'regua_max': regua_fim.isoformat(),
        'periodo_inicio_fmt': di.strftime('%d/%m/%Y'),
        'periodo_fim_fmt': df.strftime('%d/%m/%Y'),
    }
    return render(request, 'faturamento_medico/listar_cancelados.html', context)


def _coletar_cards_map_exames_solicitante(request):
    """Aplica filtros da tela Exames por Solicitante e retorna cards_map agregado."""
    empresa_id = request.session.get('empresa_id')
    if empresa_id:
        qs_base = FaturamentoMedico.objects.filter(empresa_id=empresa_id)
    else:
        qs_base = FaturamentoMedico.objects.all()

    hoje = date.today()
    di_padrao, df_padrao = _periodo_filtro_padrao(hoje)
    di = _parse_data_filtro(request.GET.get('data_inicio')) or di_padrao
    df = _parse_data_filtro(request.GET.get('data_fim')) or df_padrao
    if di > df:
        di, df = df, di

    solicitantes_sel = [s.strip() for s in request.GET.getlist('solicitante') if s and str(s).strip()]
    medicos_sel = [s.strip() for s in request.GET.getlist('medico') if s and str(s).strip()]
    modalidades_sel = _parse_modalidades_filtro(request)
    status_agendamento_sel = [
        s.strip() for s in request.GET.getlist('status_agendamento') if s and str(s).strip()
    ]
    convenios_sel = [c.strip() for c in request.GET.getlist('convenio') if c and str(c).strip()]
    qs_periodo = qs_base.filter(data__gte=di, data__lte=df)

    freq_solicitante = defaultdict(int)
    for raw in qs_periodo.values_list('medico_solicitante', flat=True):
        nome = (raw or '').strip()
        if nome:
            freq_solicitante[nome] += 1

    grafia_para_apelido, apelido_info, _qtd_auto_apelido = _preparar_apelidos_solicitante_periodo_ou_vazio(
        empresa_id,
        freq_solicitante.keys(),
        freq_solicitante,
    )
    mapa_solicitante, grupos_solicitante = _construir_grupos_solicitante(
        freq_solicitante.keys(),
        freq_solicitante,
        empresa_id=empresa_id,
        grafia_para_apelido=grafia_para_apelido,
        apelido_info=apelido_info,
    )

    qs = _filtrar_por_status_agendamento(qs_periodo, status_agendamento_sel)
    qs = _filtrar_por_convenios(qs, convenios_sel)
    qs = _filtrar_por_solicitantes(qs, solicitantes_sel, grupos_solicitante)
    qs = _filtrar_por_medicos(qs, medicos_sel)
    qs = qs.order_by('-data', 'nome')

    codigos_modalidade = [codigo for codigo, _ in MODALIDADES_SOLICITANTE]
    periodo_multimes = _periodo_abrange_mais_de_um_mes(di, df)
    incluir_lista_detalhada = bool(
        solicitantes_sel or medicos_sel or modalidades_sel or convenios_sel
    )
    cards_map = defaultdict(lambda: _novo_resumo_solicitante(codigos_modalidade, periodo_multimes))

    from django.db.models import prefetch_related_objects

    def _acumular_faturamento_card(faturamento):
        raw_solicitante = (faturamento.medico_solicitante or '').strip()
        solicitante_apelido = _canonico_solicitante(
            faturamento.medico_solicitante,
            mapa_solicitante,
            grafia_para_apelido,
        )
        solicitante_linha = (
            solicitante_apelido or raw_solicitante or SOLICITANTE_NAO_INFORMADO
        )
        itens = list(faturamento.itens_servico.all())

        def _acumular_card(modalidade, valor):
            cod_mod = _normalizar_codigo_modalidade(modalidade)
            if not _modalidade_permitida(cod_mod, modalidades_sel):
                return
            chave_card = solicitante_apelido or solicitante_linha
            card = cards_map[chave_card]
            _acumular_modalidade_resumo(card, modalidade, valor, codigos_modalidade)
            if periodo_multimes and faturamento.data:
                chave_mes = (faturamento.data.year, faturamento.data.month)
                _acumular_modalidade_resumo(card['meses'][chave_mes], modalidade, valor, codigos_modalidade)

        if not itens:
            _acumular_card(
                _modalidade_faturamento_item(faturamento),
                faturamento.total or 0,
            )
            return
        for item in itens:
            valor_item = item.total if item.total is not None else (item.valor or 0)
            _acumular_card(
                _modalidade_faturamento_item(faturamento, item),
                valor_item,
            )

    lote_cards: list = []
    for faturamento in qs.iterator(chunk_size=250):
        lote_cards.append(faturamento)
        if len(lote_cards) < 250:
            continue
        prefetch_related_objects(lote_cards, 'itens_servico')
        for fat in lote_cards:
            _acumular_faturamento_card(fat)
        lote_cards = []
    if lote_cards:
        prefetch_related_objects(lote_cards, 'itens_servico')
        for fat in lote_cards:
            _acumular_faturamento_card(fat)

    meses_periodo = _meses_no_periodo(di, df) if periodo_multimes else [(di.year, di.month)]
    return {
        'empresa_id': empresa_id,
        'di': di,
        'df': df,
        'periodo_fmt': f'{di.strftime("%d/%m/%Y")} → {df.strftime("%d/%m/%Y")}',
        'periodo_multimes': periodo_multimes,
        'meses_periodo': meses_periodo,
        'codigos_modalidade': codigos_modalidade,
        'cards_map': cards_map,
        'filtros': {
            'data_inicio': di.isoformat(),
            'data_fim': df.isoformat(),
            'solicitante': solicitantes_sel,
            'medico': medicos_sel,
            'modalidade': modalidades_sel,
            'status_agendamento': status_agendamento_sel,
            'convenio': convenios_sel,
        },
    }


def _montar_pivot_resumo_mes_solicitante(cards_map, codigos_modalidade, meses_periodo, periodo_multimes):
    """Monta tabelas pivot: modalidades nas linhas, meses nas colunas."""
    tabelas = []
    for nome, dados in sorted(cards_map.items(), key=lambda x: (-x[1]['total'], x[0].lower())):
        tem_outros = bool(dados.get('outros'))
        if periodo_multimes:
            for dm in dados.get('meses', {}).values():
                if dm.get('outros'):
                    tem_outros = True
                    break

        linhas_codigos = list(codigos_modalidade)
        if tem_outros:
            linhas_codigos.append('OUTROS')

        meses_colunas = [
            {'label': f'{mes:02d}/{ano}', 'ano': ano, 'mes': mes}
            for ano, mes in meses_periodo
        ]

        linhas = []
        for codigo in linhas_codigos:
            celulas = []
            total_linha = 0
            for ano, mes in meses_periodo:
                if periodo_multimes:
                    dm = dados['meses'].get((ano, mes), {})
                    qtd = dm.get('outros', 0) if codigo == 'OUTROS' else dm.get('modalidades', {}).get(codigo, 0)
                else:
                    qtd = dados.get('outros', 0) if codigo == 'OUTROS' else dados.get('modalidades', {}).get(codigo, 0)
                celulas.append(qtd)
                total_linha += qtd
            linhas.append({
                'rotulo': ROTULOS_MODALIDADE_RELATORIO.get(codigo, codigo),
                'celulas': celulas,
                'total': total_linha,
            })

        totais_mes = []
        for ano, mes in meses_periodo:
            if periodo_multimes:
                dm = dados['meses'].get((ano, mes), {})
                totais_mes.append(dm.get('total', 0))
            else:
                totais_mes.append(dados.get('total', 0))

        tabelas.append({
            'nome': nome,
            'total_exames': dados.get('total', 0),
            'meses_colunas': meses_colunas,
            'linhas': linhas,
            'totais_mes': totais_mes,
        })
    return tabelas


def _excel_nome_aba_solicitante(nome, usados: set[str]) -> str:
    base = re.sub(r'[\\/*?:\[\]]', '', (nome or 'Solicitante').strip()) or 'Solicitante'
    base = base[:28]
    titulo = base
    contador = 2
    while titulo in usados:
        sufixo = f' ({contador})'
        titulo = f'{base[:28 - len(sufixo)]}{sufixo}'
        contador += 1
    usados.add(titulo)
    return titulo


def _montar_contexto_resumo_mes_solicitante(request):
    coleta = _coletar_cards_map_exames_solicitante(request)
    empresa_id = coleta.get('empresa_id')
    if not empresa_id:
        return None, coleta

    tabelas = _montar_pivot_resumo_mes_solicitante(
        coleta['cards_map'],
        coleta['codigos_modalidade'],
        coleta['meses_periodo'],
        coleta['periodo_multimes'],
    )

    try:
        empresa = Empresa.objects.get(id=empresa_id)
    except Empresa.DoesNotExist:
        empresa = None

    context = {
        'empresa': empresa,
        'tabelas': tabelas,
        'periodo_fmt': coleta['periodo_fmt'],
        'periodo_multimes': coleta['periodo_multimes'],
        'qtd_meses': len(coleta['meses_periodo']),
        'filtros': coleta['filtros'],
        'total_exames': sum(t['total_exames'] for t in tabelas),
        'data_impressao': timezone.localtime(timezone.now()),
        'redirect_qs': request.GET.urlencode(),
    }
    return context, coleta


def _montar_workbook_resumo_mes_solicitante(context):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side

    wb = Workbook()
    wb.remove(wb.active)

    banner_fill = PatternFill(start_color='1F3864', end_color='1F3864', fill_type='solid')
    banner_font = Font(bold=True, color='FFFFFF', size=12)
    header_fill = PatternFill(start_color='BDD7EE', end_color='BDD7EE', fill_type='solid')
    total_fill = PatternFill(start_color='F2F2F2', end_color='F2F2F2', fill_type='solid')
    bold = Font(bold=True)
    lado = Side(style='thin', color='8EAADB')
    borda = Border(left=lado, right=lado, top=lado, bottom=lado)
    center = Alignment(horizontal='center', vertical='center')
    left = Alignment(horizontal='left', vertical='center')

    empresa = context.get('empresa')
    data_impressao = context.get('data_impressao')
    periodo_fmt = context.get('periodo_fmt') or ''
    qtd_meses = context.get('qtd_meses') or 0
    tabelas = context.get('tabelas') or []
    usados: set[str] = set()

    for tabela in tabelas:
        ws = wb.create_sheet(title=_excel_nome_aba_solicitante(tabela['nome'], usados))
        row = 1
        num_cols = 1 + len(tabela['meses_colunas']) + 1

        if empresa:
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
            cell = ws.cell(row=row, column=1, value=empresa.razao)
            cell.font = banner_font
            cell.fill = banner_fill
            cell.alignment = center
            row += 1
            if empresa.cnpj:
                ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
                ws.cell(row=row, column=1, value=f'CNPJ {empresa.cnpj}').alignment = center
                row += 1

        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
        ws.cell(row=row, column=1, value='RESUMO POR MÊS / MÉDICO SOLICITANTE').font = bold
        row += 1
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
        ws.cell(row=row, column=1, value=(tabela['nome'] or '').upper()).font = bold
        row += 1

        meta = (
            f'Impressão em {data_impressao:%d/%m/%Y %H:%M}'
            f' · Período {periodo_fmt}'
            f' · {qtd_meses} mês(es) no período'
            f' · {tabela["total_exames"]} exame(s)'
            f' · Modalidades nas linhas · Meses nas colunas'
        )
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
        ws.cell(row=row, column=1, value=meta)
        row += 2

        col = 1
        headers = ['Modalidade'] + [c['label'] for c in tabela['meses_colunas']] + ['Total']
        for titulo_col in headers:
            cell = ws.cell(row=row, column=col, value=titulo_col)
            cell.font = bold
            cell.fill = header_fill
            cell.alignment = center if col > 1 else left
            cell.border = borda
            col += 1
        row += 1

        for linha in tabela['linhas']:
            valores = [linha['rotulo']]
            valores.extend(linha['celulas'])
            valores.append(linha['total'] or '')
            for col_idx, valor in enumerate(valores, start=1):
                cell = ws.cell(row=row, column=col_idx, value=valor if valor else '—')
                cell.border = borda
                cell.alignment = left if col_idx == 1 else center
            row += 1

        totais = ['Total'] + list(tabela['totais_mes']) + [tabela['total_exames']]
        for col_idx, valor in enumerate(totais, start=1):
            cell = ws.cell(row=row, column=col_idx, value=valor if valor else '—')
            cell.font = bold
            cell.fill = total_fill
            cell.border = borda
            cell.alignment = left if col_idx == 1 else center

        from openpyxl.utils import get_column_letter

        ws.column_dimensions['A'].width = 34
        for col_idx in range(2, num_cols + 1):
            ws.column_dimensions[get_column_letter(col_idx)].width = 12

    if not wb.sheetnames:
        wb.create_sheet('Resumo')
    return wb


def _qtd_exames_grupo_ranking(dados_resumo, grupo_key: str) -> int:
    mods = dados_resumo.get('modalidades') or {}
    if grupo_key == 'MG_CR':
        return int(mods.get('MG', 0) or 0) + int(mods.get('CR', 0) or 0)
    if grupo_key == 'DEMAIS':
        demais = int(dados_resumo.get('outros', 0) or 0)
        demais += int(mods.get('EC', 0) or 0)
        demais += int(mods.get('EG', 0) or 0)
        return demais
    return int(mods.get(grupo_key, 0) or 0)


def _parse_ranking_top(request) -> int | None:
    """None = todos; 10/20/30 = limitar posições exibidas."""
    raw = (request.GET.get('ranking_top') or '').strip().lower()
    if not raw or raw in ('todos', 'all', '0'):
        return None
    try:
        n = int(raw)
    except (TypeError, ValueError):
        return None
    if n in RANKING_TOP_OPCOES:
        return n
    return None


def _rotulo_ranking_top(limite: int | None) -> str:
    if limite is None:
        return 'Todos'
    return f'{limite} primeiros'


def _limitar_lista_ranking(itens: list[dict], limite: int | None) -> list[dict]:
    if limite is None:
        return itens
    return itens[:limite]


def _montar_ranking_total_solicitante(cards_map, limite: int | None = None) -> list[dict]:
    itens = [
        {'nome': nome, 'qtd': int(dados.get('total') or 0)}
        for nome, dados in cards_map.items()
        if int(dados.get('total') or 0) > 0
    ]
    itens.sort(key=lambda x: (-x['qtd'], x['nome'].lower()))
    for pos, item in enumerate(itens, start=1):
        item['posicao'] = pos
    return _limitar_lista_ranking(itens, limite)


def _montar_ranking_colunas_modalidade_solicitante(cards_map, limite: int | None = None) -> list[dict]:
    colunas = []
    for grupo_key, label in RANKING_GRUPOS_MODALIDADE_SOLICITANTE:
        ranked = []
        for nome, dados in cards_map.items():
            qtd = _qtd_exames_grupo_ranking(dados, grupo_key)
            if qtd <= 0:
                continue
            ranked.append({'nome': nome, 'qtd': qtd})
        ranked.sort(key=lambda x: (-x['qtd'], x['nome'].lower()))
        for pos, item in enumerate(ranked, start=1):
            item['posicao'] = pos
        ranked = _limitar_lista_ranking(ranked, limite)
        colunas.append({'key': grupo_key, 'label': label, 'itens': ranked})
    return colunas


def _montar_contexto_ranking_solicitante(request):
    coleta = _coletar_cards_map_exames_solicitante(request)
    empresa_id = coleta.get('empresa_id')
    if not empresa_id:
        return None, coleta

    limite_top = _parse_ranking_top(request)
    cards_map = coleta['cards_map']
    ranking_total_completo = _montar_ranking_total_solicitante(cards_map, limite=None)
    ranking_total = _limitar_lista_ranking(ranking_total_completo, limite_top)
    ranking_modalidade = _montar_ranking_colunas_modalidade_solicitante(cards_map, limite_top)

    qs_sem_top = request.GET.copy()
    qs_sem_top.pop('ranking_top', None)
    ranking_query_pairs = [
        (chave, valor)
        for chave in qs_sem_top
        for valor in qs_sem_top.getlist(chave)
    ]

    try:
        empresa = Empresa.objects.get(id=empresa_id)
    except Empresa.DoesNotExist:
        empresa = None

    context = {
        'empresa': empresa,
        'periodo_fmt': coleta['periodo_fmt'],
        'filtros': coleta['filtros'],
        'total_exames': sum(item['qtd'] for item in ranking_total_completo),
        'qtd_solicitantes': len(ranking_total_completo),
        'qtd_solicitantes_exibidos': len(ranking_total),
        'ranking_total': ranking_total,
        'ranking_modalidade': ranking_modalidade,
        'ranking_top': limite_top if limite_top is not None else '',
        'ranking_top_label': _rotulo_ranking_top(limite_top),
        'ranking_top_opcoes': RANKING_TOP_OPCOES,
        'ranking_query_pairs': ranking_query_pairs,
        'data_impressao': timezone.localtime(timezone.now()),
        'redirect_qs': qs_sem_top.urlencode(),
        'export_qs': request.GET.urlencode(),
    }
    return context, coleta


def _montar_workbook_ranking_solicitante(context):
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Border, Side, Alignment
    wb = Workbook()
    header_fill = PatternFill(start_color='BDD7EE', end_color='BDD7EE', fill_type='solid')
    bold = Font(bold=True)
    lado = Side(style='thin', color='8EAADB')
    borda = Border(left=lado, right=lado, top=lado, bottom=lado)
    center = Alignment(horizontal='center', vertical='center')
    left = Alignment(horizontal='left', vertical='center')

    empresa = context.get('empresa')
    periodo_fmt = context.get('periodo_fmt') or ''
    ranking_top_label = context.get('ranking_top_label') or 'Todos'

    def _cabecalho_planilha(ws, titulo: str):
        row = 1
        if empresa:
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
            ws.cell(row=row, column=1, value=empresa.razao).font = bold
            row += 1
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
        ws.cell(row=row, column=1, value=titulo).font = bold
        row += 1
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=3)
        ws.cell(
            row=row,
            column=1,
            value=f'Período {periodo_fmt} · Exibindo {ranking_top_label}',
        )
        return row + 2

    ws_total = wb.active
    ws_total.title = 'Ranking total'
    row = _cabecalho_planilha(ws_total, 'Quem mais solicitou exames — total')
    for col, titulo in enumerate(['#', 'Solicitante (apelido)', 'Qtd. exames'], start=1):
        cell = ws_total.cell(row=row, column=col, value=titulo)
        cell.font = bold
        cell.fill = header_fill
        cell.border = borda
        cell.alignment = center if col != 2 else left
    row += 1
    for item in context.get('ranking_total') or []:
        ws_total.cell(row=row, column=1, value=item['posicao']).border = borda
        ws_total.cell(row=row, column=1).alignment = center
        ws_total.cell(row=row, column=2, value=item['nome']).border = borda
        ws_total.cell(row=row, column=3, value=item['qtd']).border = borda
        ws_total.cell(row=row, column=3).alignment = center
        row += 1
    ws_total.column_dimensions['A'].width = 6
    ws_total.column_dimensions['B'].width = 42
    ws_total.column_dimensions['C'].width = 14

    ws_mod = wb.create_sheet('Por modalidade')
    row = _cabecalho_planilha(ws_mod, 'Ranking por modalidade')
    for col, titulo in enumerate(['Modalidade', '#', 'Solicitante', 'Qtd.'], start=1):
        cell = ws_mod.cell(row=row, column=col, value=titulo)
        cell.font = bold
        cell.fill = header_fill
        cell.border = borda
        cell.alignment = center if col != 3 else left
    row += 1
    for col_mod in context.get('ranking_modalidade') or []:
        label = col_mod.get('label') or ''
        for item in col_mod.get('itens') or []:
            ws_mod.cell(row=row, column=1, value=label).border = borda
            ws_mod.cell(row=row, column=2, value=item['posicao']).border = borda
            ws_mod.cell(row=row, column=2).alignment = center
            ws_mod.cell(row=row, column=3, value=item['nome']).border = borda
            ws_mod.cell(row=row, column=4, value=item['qtd']).border = borda
            ws_mod.cell(row=row, column=4).alignment = center
            row += 1
    ws_mod.column_dimensions['A'].width = 22
    ws_mod.column_dimensions['B'].width = 6
    ws_mod.column_dimensions['C'].width = 42
    ws_mod.column_dimensions['D'].width = 10

    return wb


def exportar_ranking_solicitante_excel(request):
    """Exporta ranking de solicitantes (total e modalidades) para Excel."""
    context, coleta = _montar_contexto_ranking_solicitante(request)
    if context is None:
        return HttpResponse('Sessão expirada. Faça login novamente.', status=403)

    wb = _montar_workbook_ranking_solicitante(context)
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    di = coleta['di'].strftime('%Y%m%d')
    df = coleta['df'].strftime('%Y%m%d')
    nome_arquivo = f'ranking_solicitante_{di}_{df}.xlsx'
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = content_disposition_header(
        as_attachment=True,
        filename=nome_arquivo,
    )
    return response


def imprimir_ranking_solicitante(request):
    """Ranking de solicitantes: total de exames e por grupo de modalidade (filtros da tela)."""
    context, _coleta = _montar_contexto_ranking_solicitante(request)
    if context is None:
        return HttpResponse('Sessão expirada. Faça login novamente.')
    return render(request, 'faturamento_medico/imprimir_ranking_solicitante.html', context)


def listar_apelidos_solicitante(request):
    """Relatório para revisão: apelidos cadastrados e grafias vinculadas no RIS."""
    if request.method == 'POST':
        acao = (request.POST.get('acao') or '').strip()
        if acao == 'salvar_apelido':
            return _salvar_apelido_solicitante(request)
        if acao == 'excluir_apelido':
            return _excluir_apelido_solicitante(request)
        if acao == 'juntar_apelidos':
            return _juntar_apelidos_solicitante(request)

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return HttpResponse('Sessão expirada. Faça login novamente.')

    termo = (request.GET.get('q') or '').strip()
    grupos = _listar_grupos_apelidos_cadastrados(empresa_id, termo)
    total_grafias = sum(g['qtd_grafias'] for g in grupos)

    try:
        empresa = Empresa.objects.get(id=empresa_id)
    except Empresa.DoesNotExist:
        empresa = None

    voltar_qs = (request.GET.get('redirect_qs') or '').strip()
    context = {
        'empresa': empresa,
        'grupos': grupos,
        'qtd_apelidos': len(grupos),
        'total_grafias': total_grafias,
        'termo_busca': termo,
        'data_impressao': timezone.localtime(timezone.now()),
        'redirect_qs': voltar_qs,
    }
    return render(request, 'faturamento_medico/listar_apelidos_solicitante.html', context)


def exportar_apelidos_solicitante_excel(request):
    """Exporta apelidos × grafias RIS para Excel."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Border, Side
    from openpyxl.utils import get_column_letter

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return HttpResponse('Sessão expirada. Faça login novamente.', status=403)

    termo = (request.GET.get('q') or '').strip()
    grupos = _listar_grupos_apelidos_cadastrados(empresa_id, termo)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Apelidos'

    header_fill = PatternFill(start_color='BDD7EE', end_color='BDD7EE', fill_type='solid')
    bold = Font(bold=True)
    lado = Side(style='thin', color='8EAADB')
    borda = Border(left=lado, right=lado, top=lado, bottom=lado)

    headers = ['Apelido', 'Grafia no RIS', 'Qtd. grafias do apelido', 'Cadastro automático']
    for col, titulo in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=col, value=titulo)
        cell.font = bold
        cell.fill = header_fill
        cell.border = borda

    row = 2
    for grupo in grupos:
        for grafia in grupo['grafias']:
            ws.cell(row=row, column=1, value=grupo['apelido']).border = borda
            ws.cell(row=row, column=2, value=grafia).border = borda
            ws.cell(row=row, column=3, value=grupo['qtd_grafias']).border = borda
            ws.cell(row=row, column=4, value='Sim' if grupo['cadastro_automatico'] else 'Não').border = borda
            row += 1

    for col_idx, width in enumerate((42, 42, 22, 18), start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = content_disposition_header(
        as_attachment=True,
        filename='apelidos_solicitante.xlsx',
    )
    return response


def imprimir_resumo_mes_solicitante(request):
    """Relatório pivot: modalidades x meses por médico solicitante (filtros da tela)."""
    context, _coleta = _montar_contexto_resumo_mes_solicitante(request)
    if context is None:
        return HttpResponse('Sessão expirada. Faça login novamente.')
    return render(request, 'faturamento_medico/imprimir_resumo_mes_solicitante.html', context)


def exportar_resumo_mes_solicitante_excel(request):
    """Exporta o resumo mês/solicitante (pivot) para Excel — uma aba por solicitante."""
    try:
        return _exportar_resumo_mes_solicitante_excel_impl(request)
    except Exception:
        logger.exception(
            'exportar_resumo_mes_solicitante_excel FATAL empresa=%s',
            request.session.get('empresa_id'),
        )
        return HttpResponse(
            'Não foi possível gerar o Excel do resumo. Reduza o período ou aplique filtros.',
            status=500,
            content_type='text/plain; charset=utf-8',
        )


def _exportar_resumo_mes_solicitante_excel_impl(request):
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        from django.contrib.auth.views import redirect_to_login

        return redirect_to_login(request.get_full_path())

    if not request.session.get('empresa_id'):
        return HttpResponse(
            'Sessão expirada. Faça login novamente.',
            status=403,
            content_type='text/plain; charset=utf-8',
        )

    try:
        context, coleta = _montar_contexto_resumo_mes_solicitante(request)
    except Exception:
        logger.exception(
            'exportar_resumo_mes_solicitante_excel coleta empresa=%s',
            request.session.get('empresa_id'),
        )
        return HttpResponse(
            'Não foi possível montar o resumo para Excel. Reduza o período ou aplique filtros.',
            status=500,
            content_type='text/plain; charset=utf-8',
        )
    if context is None:
        return HttpResponse(
            'Sessão expirada. Faça login novamente.',
            status=403,
            content_type='text/plain; charset=utf-8',
        )

    try:
        wb = _montar_workbook_resumo_mes_solicitante(context)
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
    except Exception:
        logger.exception(
            'exportar_resumo_mes_solicitante_excel arquivo empresa=%s',
            request.session.get('empresa_id'),
        )
        return HttpResponse(
            'Não foi possível gerar o arquivo Excel do resumo. Tente com um período menor.',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    di = coleta['di'].strftime('%Y%m%d')
    df = coleta['df'].strftime('%Y%m%d')
    nome_arquivo = f'resumo_mes_solicitante_{di}_{df}.xlsx'
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = content_disposition_header(
        as_attachment=True,
        filename=nome_arquivo,
    )
    return response


def _valor_pago_item_grid(item, valor_tabela) -> Decimal | None:
    """Valor pago na grade: campo RIS ou total conferido (ver valor_pago_grade_item)."""
    from faturamento_medico.services.valor_pago_exibicao import valor_pago_grade_item

    return valor_pago_grade_item(item)


def _valor_desconto_linha(linha):
    """Desconto do item RIS ou, se zero, diferença bruto−líquido da NF vinculada."""
    vd = linha.get('valor_desconto')
    if vd is not None and vd != 0:
        return Decimal(str(vd))
    notas = linha.get('notas_vinculadas') or []
    if len(notas) == 1:
        bruto = notas[0].get('valor_bruto')
        liquido = notas[0].get('valor_liquido')
        if bruto is not None and liquido is not None:
            desconto = Decimal(str(bruto)) - Decimal(str(liquido))
            return desconto if desconto > 0 else Decimal('0')
    return Decimal('0')


_ILLEGAL_CHARACTERS_EXCEL_RE = re.compile(r'[\000-\010]|[\013-\014]|[\016-\037]')


def _valor_celula_excel(valor):
    """Remove caracteres de controle proibidos no XML do Excel (openpyxl)."""
    if isinstance(valor, str):
        return _ILLEGAL_CHARACTERS_EXCEL_RE.sub('', valor)
    return valor


def _notas_vinculo_export_rapido(nota_fiscal: str | None) -> list[dict]:
    """NF só pelo campo do RIS — usado em export grande para evitar timeout."""
    nf = (nota_fiscal or '').strip()
    if not nf:
        return []
    return [{'numero': nf, 'valor_fmt': '', 'forma_pagamento': '-', 'manual': False, 'discriminacao': ''}]


def _excel_texto_nf_linha(linha):
    qtd = linha.get('qtd_notas') or 0
    if qtd == 0:
        return 'Sem NF'
    notas = linha.get('notas_vinculadas') or []
    if qtd == 1 and notas:
        nota = notas[0]
        partes = [f"NF {nota.get('numero', '-')}"]
        if nota.get('valor_fmt'):
            partes.append(f"R$ {nota['valor_fmt']}")
        forma = nota.get('forma_pagamento_exibicao') or nota.get('forma_pagamento')
        if forma and str(forma).strip() and str(forma).strip() != '-':
            partes.append(str(forma).strip())
        if nota.get('manual'):
            partes.append('Manual')
        return ' · '.join(partes)
    return f'{qtd} notas'


def _excel_texto_nf_sem_valor_linha(linha):
    """NF e forma de pagamento, sem valor monetário (coluna extra no Excel de lançamentos)."""
    qtd = linha.get('qtd_notas') or 0
    if qtd == 0:
        return 'Sem NF'
    notas = linha.get('notas_vinculadas') or []

    def _texto_uma_nota(nota):
        partes = [f"NF {nota.get('numero', '-')}"]
        forma = nota.get('forma_pagamento')
        if forma and str(forma).strip() and str(forma).strip() != '-':
            partes.append(str(forma).strip())
        if nota.get('manual'):
            partes.append('Manual')
        return ' - '.join(partes)

    if qtd == 1 and notas:
        return _texto_uma_nota(notas[0])
    if notas:
        return ' | '.join(_texto_uma_nota(n) for n in notas)
    return f'{qtd} notas'


def _excel_discriminacao_linha(linha):
    qtd = linha.get('qtd_notas') or 0
    if qtd == 0:
        return ''
    notas = linha.get('notas_vinculadas') or []

    def _texto_plano(texto):
        if not texto:
            return ''
        return re.sub(r'\s+', ' ', str(texto).replace('\r\n', ' ').replace('\n', ' ')).strip()

    if qtd == 1 and notas:
        disc = _texto_plano(notas[0].get('discriminacao'))
        return disc or '-'
    partes = []
    for nota in notas:
        numero = nota.get('numero', '-')
        disc = _texto_plano(nota.get('discriminacao'))
        partes.append(f"NF {numero}: {disc}" if disc else f"NF {numero}")
    return ' | '.join(partes) if partes else f'{qtd} notas'


def _qs_filtrada_exames_solicitante(request, empresa_id):
    """QuerySet de faturamentos com filtros GET (sem agrupar solicitante na tela)."""
    if empresa_id:
        qs_base = FaturamentoMedico.objects.filter(empresa_id=empresa_id)
    else:
        qs_base = FaturamentoMedico.objects.all()

    hoje = date.today()
    di_padrao, df_padrao = _periodo_filtro_padrao(hoje)
    di = _parse_data_filtro(request.GET.get('data_inicio')) or di_padrao
    df = _parse_data_filtro(request.GET.get('data_fim')) or df_padrao
    if di > df:
        di, df = df, di

    solicitantes_sel = [s.strip() for s in request.GET.getlist('solicitante') if s and str(s).strip()]
    medicos_sel = [s.strip() for s in request.GET.getlist('medico') if s and str(s).strip()]
    modalidades_sel = _parse_modalidades_filtro(request)
    status_agendamento_sel = [
        s.strip() for s in request.GET.getlist('status_agendamento') if s and str(s).strip()
    ]
    convenios_sel = [c.strip() for c in request.GET.getlist('convenio') if c and str(c).strip()]
    qs_periodo = qs_base.filter(data__gte=di, data__lte=df)

    freq_solicitante = defaultdict(int)
    for raw in qs_periodo.values_list('medico_solicitante', flat=True).iterator(chunk_size=500):
        nome = (raw or '').strip()
        if nome:
            freq_solicitante[nome] += 1

    grafia_para_apelido, apelido_info, _qtd = _preparar_apelidos_solicitante_export(
        empresa_id,
        freq_solicitante.keys(),
    )
    mapa_solicitante, grupos_solicitante = _construir_grupos_solicitante(
        freq_solicitante.keys(),
        freq_solicitante,
        empresa_id=empresa_id,
        grafia_para_apelido=grafia_para_apelido,
        apelido_info=apelido_info,
    )

    qs = _filtrar_por_status_agendamento(qs_periodo, status_agendamento_sel)
    qs = _filtrar_por_convenios(qs, convenios_sel)
    qs = _filtrar_por_solicitantes(qs, solicitantes_sel, grupos_solicitante)
    qs = _filtrar_por_medicos(qs, medicos_sel)
    return {
        'di': di,
        'df': df,
        'qs': qs,
        'solicitantes_sel': solicitantes_sel,
        'medicos_sel': medicos_sel,
        'modalidades_sel': modalidades_sel,
        'convenios_sel': convenios_sel,
        'grupos_solicitante': grupos_solicitante,
        'mapa_solicitante': mapa_solicitante,
        'grafia_para_apelido': grafia_para_apelido,
    }


def _checar_viabilidade_export_lancamentos(request) -> HttpResponse | None:
    """Responde cedo se o período/filtros provavelmente estouram o tempo do Render."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return None
    try:
        ctx = _qs_filtrada_exames_solicitante(request, empresa_id)
    except Exception:
        return None
    di, df = ctx['di'], ctx['df']
    dias = (df - di).days + 1
    estreito = bool(ctx['solicitantes_sel'] or ctx['medicos_sel'] or ctx['convenios_sel'])
    try:
        qtd_fat = ctx['qs'].count()
    except Exception:
        return None
    if qtd_fat > 9000:
        return HttpResponse(
            f'{qtd_fat:,} faturamento(s) no filtro — use solicitante/médico/convênio ou menos dias.'
            .replace(',', '.'),
            status=400,
            content_type='text/plain; charset=utf-8',
        )
    if dias > 20 and not estreito and qtd_fat > 1200:
        return HttpResponse(
            'Mês inteiro com muitos exames: marque ao menos um solicitante ou médico '
            '(ou reduza o período) e exporte de novo.',
            status=400,
            content_type='text/plain; charset=utf-8',
        )
    return None


def _coletar_grid_linhas_exames_solicitante(request, *, para_excel=False):
    """Lista detalhada de lançamentos com os filtros da tela Exames por Solicitante."""
    from django.db import close_old_connections

    close_old_connections()
    empresa_id = request.session.get('empresa_id')
    ctx = _qs_filtrada_exames_solicitante(request, empresa_id)
    di, df = ctx['di'], ctx['df']
    qs = ctx['qs'].order_by('-data', 'nome')
    modalidades_sel = ctx['modalidades_sel']
    mapa_solicitante = ctx['mapa_solicitante']
    grafia_para_apelido = ctx['grafia_para_apelido']

    freq_solicitante = defaultdict(int)
    for raw in qs.values_list('medico_solicitante', flat=True).iterator(chunk_size=500):
        nome = (raw or '').strip()
        if nome:
            freq_solicitante[nome] += 1

    ids_lotes_int = ids_lotes_internos(empresa_id) if empresa_id else set()
    grid_linhas = []
    totais_solicitante = defaultdict(int)

    from django.db.models import prefetch_related_objects

    from faturamento_medico.services.vincular_nota_solicitante import (
        carregar_notas_por_data,
        notas_linha_para_json,
        preparar_indice_vinculo_export,
        resolver_notas_linha,
        serializar_nota_linha_excel,
    )

    if para_excel:
        vincular_nf_completo = True
    else:
        try:
            qtd_faturamentos = qs.count()
        except Exception:
            qtd_faturamentos = None
        vincular_nf_completo = (
            qtd_faturamentos is None or qtd_faturamentos <= _LIMITE_FATURAMENTOS_VINCULO_NF_EXPORT
        )

    notas_por_data = {}
    cache_notas_manuais_export = None
    indice_vinculo_export = None
    if vincular_nf_completo:
        try:
            notas_por_data = carregar_notas_por_data(empresa_id, di, df)
        except Exception:
            logger.exception(
                'carregar_notas_por_data falhou empresa=%s periodo=%s..%s periodo_export=%s',
                empresa_id,
                di,
                df,
                para_excel,
            )
            notas_por_data = {}
        if para_excel:
            try:
                if notas_por_data:
                    indice_vinculo_export = preparar_indice_vinculo_export(notas_por_data)
            except Exception:
                logger.exception('preparar_indice_vinculo_export falhou empresa=%s', empresa_id)
                indice_vinculo_export = None
    serializar_nf = serializar_nota_linha_excel if para_excel else None

    def _processar_faturamentos_export(faturamentos: list):
        for fat in faturamentos:
            raw_solicitante = (fat.medico_solicitante or '').strip()
            solicitante_apelido = _canonico_solicitante(
                fat.medico_solicitante,
                mapa_solicitante,
                grafia_para_apelido,
            )
            solicitante_linha = (
                solicitante_apelido
                or raw_solicitante
                or SOLICITANTE_NAO_INFORMADO
            )
            itens = list(fat.itens_servico.all())

            def _registrar_linha(procedimento, modalidade, valor, item=None, *, _fat=fat):
                nonlocal grid_linhas
                if not _modalidade_permitida(_normalizar_codigo_modalidade(modalidade), modalidades_sel):
                    return
                if len(grid_linhas) >= _LIMITE_LINHAS_COLETA_EXCEL:
                    raise LancamentosExportLimiteExcedido(
                        len(grid_linhas) + 1,
                        _LIMITE_LINHAS_COLETA_EXCEL,
                    )
                status_label, _status_css = _status_linha_faturamento(
                    _fat, item, ids_internos=ids_lotes_int
                )
                status_ag_label, status_ag_css = _badge_status_agendamento(_fat.status_agendamento)
                if vincular_nf_completo:
                    try:
                        notas_vinculadas = resolver_notas_linha(
                            notas_por_data,
                            empresa_id,
                            _fat.nome or '',
                            _fat.data,
                            _fat.nota_fiscal,
                            serializar_fn=serializar_nf,
                            cache_manuais=cache_notas_manuais_export if para_excel else None,
                            indice_export=indice_vinculo_export if para_excel else None,
                        )
                    except Exception:
                        logger.exception(
                            'resolver_notas_linha falhou faturamento_id=%s (export excel=%s)',
                            _fat.pk,
                            para_excel,
                        )
                        notas_vinculadas = []
                else:
                    notas_vinculadas = _notas_vinculo_export_rapido(_fat.nota_fiscal)
                valor_desconto_item = (
                    item.valor_desconto if item is not None and item.valor_desconto else Decimal('0')
                )
                linha = {
                    'data': _fat.data,
                    'data_fmt': _fat.data.strftime('%d/%m/%Y') if _fat.data else '-',
                    'paciente': _fat.nome or '-',
                    'procedimento': procedimento,
                    'modalidade': modalidade or '-',
                    'status': status_label,
                    'status_agendamento': status_ag_label,
                    'status_agendamento_css': status_ag_css,
                    'valor': valor,
                    'valor_fmt': _moeda_br(valor),
                    'valor_desconto': valor_desconto_item,
                    'solicitante': solicitante_linha,
                    'medico': _rotulo_medico_faturamento(_fat),
                    'convenio': _fat.convenio or '-',
                    'notas_vinculadas': notas_vinculadas,
                    'qtd_notas': len(notas_vinculadas),
                    'notas_json': (
                        ''
                        if para_excel
                        else (notas_linha_para_json(notas_vinculadas) if len(notas_vinculadas) > 1 else '')
                    ),
                    'nf_export_simplificado': not vincular_nf_completo,
                }
                linha['valor_desconto_efetivo'] = _valor_desconto_linha(linha)
                linha['valor_desconto_fmt'] = _moeda_br(linha['valor_desconto_efetivo'])
                grid_linhas.append(linha)
                totais_solicitante[solicitante_linha] += 1

            if not itens:
                _registrar_linha(
                    fat.servico or '-',
                    _modalidade_faturamento_item(fat),
                    fat.total or 0,
                )
                continue
            for item in itens:
                valor_item = item.total if item.total is not None else (item.valor or 0)
                _registrar_linha(
                    item.servico or '-',
                    _modalidade_faturamento_item(fat, item),
                    valor_item,
                    item,
                )

    lote_fat: list = []
    for faturamento in qs.iterator(chunk_size=200):
        lote_fat.append(faturamento)
        if len(lote_fat) < 200:
            continue
        prefetch_related_objects(lote_fat, 'itens_servico')
        _processar_faturamentos_export(lote_fat)
        lote_fat = []

    if lote_fat:
        prefetch_related_objects(lote_fat, 'itens_servico')
        _processar_faturamentos_export(lote_fat)

    grid_linhas.sort(key=lambda linha: (
        -totais_solicitante.get(linha['solicitante'], 0),
        -(linha['data'].toordinal() if linha.get('data') else 0),
        (linha.get('paciente') or '').lower(),
    ))

    aviso_nf = ''
    if not vincular_nf_completo and grid_linhas:
        aviso_nf = (
            'Exportação com vínculo NF simplificado (somente número no RIS) '
            'para concluir em tempo hábil. Use filtro de solicitante/médico para NF completa.'
        )

    return {
        'empresa_id': empresa_id,
        'di': di,
        'df': df,
        'periodo_fmt': f'{di.strftime("%d/%m/%Y")} → {df.strftime("%d/%m/%Y")}',
        'grid_linhas': grid_linhas,
        'valor_total': sum((linha.get('valor') or 0) for linha in grid_linhas),
        'aviso_nf_export': aviso_nf,
    }


def _montar_workbook_lancamentos_solicitante(empresa, coleta):
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = 'Lancamentos'

    banner_fill = PatternFill(start_color='1F3864', end_color='1F3864', fill_type='solid')
    banner_font = Font(bold=True, color='FFFFFF', size=12)
    header_fill = PatternFill(start_color='BDD7EE', end_color='BDD7EE', fill_type='solid')
    total_fill = PatternFill(start_color='F2F2F2', end_color='F2F2F2', fill_type='solid')
    bold = Font(bold=True)
    lado = Side(style='thin', color='8EAADB')
    borda = Border(left=lado, right=lado, top=lado, bottom=lado)
    center = Alignment(horizontal='center', vertical='center')
    left = Alignment(horizontal='left', vertical='center', wrap_text=True)
    right = Alignment(horizontal='right', vertical='center')

    headers = [
        'Data', 'Paciente', 'Exame', 'Modalidade', 'Status da agenda',
        'Status conferência', 'Valor', 'Valor desconto', 'NF / Pagamento',
        'NF e forma de pagamento',
        'Discriminação', 'Solicitante', 'Médico', 'Convênio',
    ]
    num_cols = len(headers)
    row = 1

    if empresa:
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
        cell = ws.cell(row=row, column=1, value=_valor_celula_excel(empresa.razao))
        cell.font = banner_font
        cell.fill = banner_fill
        cell.alignment = center
        row += 1
        if empresa.cnpj:
            ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
            ws.cell(row=row, column=1, value=f'CNPJ {empresa.cnpj}').alignment = center
            row += 1

    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
    ws.cell(row=row, column=1, value='LISTA DE EXAMES — EXAMES POR SOLICITANTE').font = bold
    row += 1
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
    ws.cell(row=row, column=1, value=f'Período {coleta["periodo_fmt"]} · {len(coleta["grid_linhas"])} lançamento(s)')
    row += 1
    aviso_nf = (coleta.get('aviso_nf_export') or '').strip()
    if aviso_nf:
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=num_cols)
        ws.cell(row=row, column=1, value=_valor_celula_excel(aviso_nf))
        row += 1
    row += 1

    for col_idx, titulo in enumerate(headers, start=1):
        cell = ws.cell(row=row, column=col_idx, value=titulo)
        cell.font = bold
        cell.fill = header_fill
        cell.border = borda
        cell.alignment = center if col_idx not in (2, 3, 9, 10, 11, 12, 13, 14) else left
    row += 1

    for linha in coleta['grid_linhas']:
        desconto = linha.get('valor_desconto_efetivo')
        if desconto is None:
            desconto = _valor_desconto_linha(linha)
        try:
            valor_num = float(linha.get('valor') or 0)
        except (TypeError, ValueError):
            valor_num = 0.0
        try:
            desconto_num = float(desconto or 0)
        except (TypeError, ValueError):
            desconto_num = 0.0
        valores = [
            linha.get('data_fmt') or '-',
            linha.get('paciente') or '-',
            linha.get('procedimento') or '-',
            linha.get('modalidade') or '-',
            linha.get('status_agendamento') or '-',
            linha.get('status') or '-',
            valor_num,
            desconto_num,
            _excel_texto_nf_linha(linha),
            _excel_texto_nf_sem_valor_linha(linha),
            _excel_discriminacao_linha(linha),
            linha.get('solicitante') or '-',
            linha.get('medico') or '-',
            linha.get('convenio') or '-',
        ]
        for col_idx, valor in enumerate(valores, start=1):
            if isinstance(valor, str):
                valor = _valor_celula_excel(valor)
            cell = ws.cell(row=row, column=col_idx, value=valor)
            cell.border = borda
            if col_idx in (7, 8):
                cell.number_format = '#,##0.00'
                cell.alignment = right
            elif col_idx == 11:
                cell.alignment = Alignment(horizontal='left', vertical='center', wrap_text=True)
            elif col_idx in (2, 3, 9, 10, 12, 13, 14):
                cell.alignment = left
            else:
                cell.alignment = center
        row += 1

    if coleta['grid_linhas']:
        total_desconto = sum(
            float(l.get('valor_desconto_efetivo') or _valor_desconto_linha(l))
            for l in coleta['grid_linhas']
        )
        ws.cell(row=row, column=1, value='Total').font = bold
        ws.cell(row=row, column=1).fill = total_fill
        ws.cell(row=row, column=1).border = borda
        total_cell = ws.cell(row=row, column=7, value=float(coleta['valor_total'] or 0))
        total_cell.number_format = '#,##0.00'
        total_cell.font = bold
        total_cell.fill = total_fill
        total_cell.border = borda
        total_cell.alignment = right
        desconto_cell = ws.cell(row=row, column=8, value=total_desconto)
        desconto_cell.number_format = '#,##0.00'
        desconto_cell.font = bold
        desconto_cell.fill = total_fill
        desconto_cell.border = borda
        desconto_cell.alignment = right
        ws.cell(row=row, column=6, value=f'{len(coleta["grid_linhas"])} exame(s)').font = bold
        for col_idx in (2, 3, 4, 5, 6, 9, 10, 11, 12, 13, 14):
            c = ws.cell(row=row, column=col_idx)
            c.fill = total_fill
            c.border = borda

    widths = [12, 32, 42, 12, 22, 18, 12, 12, 28, 22, 52, 28, 24, 22]
    for col_idx, width in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    return wb


def exportar_lancamentos_solicitante_excel(request):
    """Exporta a tabela de lançamentos (lista de exames) para Excel."""
    try:
        return _exportar_lancamentos_solicitante_excel_impl(request)
    except Exception:
        logger.exception(
            'exportar_lancamentos_solicitante_excel FATAL empresa=%s',
            request.session.get('empresa_id'),
        )
        return HttpResponse(
            'Não foi possível gerar o Excel. Reduza o período, aplique filtros '
            '(solicitante, médico, convênio) e tente novamente. '
            'Se persistir, verifique os logs do servidor.',
            status=500,
            content_type='text/plain; charset=utf-8',
        )


def _exportar_lancamentos_solicitante_excel_impl(request):
    user = getattr(request, 'user', None)
    if user is None or not user.is_authenticated:
        from django.contrib.auth.views import redirect_to_login

        return redirect_to_login(request.get_full_path())

    bloqueio = _checar_viabilidade_export_lancamentos(request)
    if bloqueio is not None:
        return bloqueio

    if not request.session.get('empresa_id'):
        return HttpResponse(
            'Sessão expirada. Faça login novamente.',
            status=403,
            content_type='text/plain; charset=utf-8',
        )

    try:
        coleta = _coletar_grid_linhas_exames_solicitante(request, para_excel=True)
    except LancamentosExportLimiteExcedido as exc:
        return HttpResponse(
            (
                f'Há mais de {exc.limite:,} lançamento(s) no período. '
                'Filtre solicitante, médico ou convênio, ou reduza as datas.'
            ).replace(',', '.'),
            status=400,
            content_type='text/plain; charset=utf-8',
        )
    except Exception:
        logger.exception(
            'exportar_lancamentos_solicitante_excel coleta empresa=%s',
            request.session.get('empresa_id'),
        )
        return HttpResponse(
            'Não foi possível montar a lista para o Excel. '
            'Reduza o período ou aplique filtros (solicitante, médico, convênio) e tente de novo.',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    if not coleta.get('empresa_id'):
        return HttpResponse(
            'Sessão expirada. Faça login novamente.',
            status=403,
            content_type='text/plain; charset=utf-8',
        )

    max_linhas_excel = 25000
    qtd_linhas = len(coleta.get('grid_linhas') or [])
    if qtd_linhas > max_linhas_excel:
        return HttpResponse(
            f'Há {qtd_linhas:,} lançamento(s) no período — limite do Excel: {max_linhas_excel:,}. '
            'Filtre solicitante/médico/convênio ou reduza as datas.'.replace(',', '.'),
            status=400,
            content_type='text/plain; charset=utf-8',
        )

    try:
        empresa = Empresa.objects.get(id=coleta['empresa_id'])
    except Empresa.DoesNotExist:
        empresa = None

    try:
        wb = _montar_workbook_lancamentos_solicitante(empresa, coleta)
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
    except Exception:
        logger.exception(
            'exportar_lancamentos_solicitante_excel arquivo empresa=%s linhas=%s',
            coleta.get('empresa_id'),
            qtd_linhas,
        )
        return HttpResponse(
            'Não foi possível gerar o arquivo Excel. '
            'Se o relatório na tela carrega, tente de novo; caso contrário, reduza o período.',
            status=500,
            content_type='text/plain; charset=utf-8',
        )

    di = coleta['di'].strftime('%Y%m%d')
    df = coleta['df'].strftime('%Y%m%d')
    nome_arquivo = f'exames_solicitante_lancamentos_{di}_{df}.xlsx'
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = content_disposition_header(
        as_attachment=True,
        filename=nome_arquivo,
    )
    return response


def listar_exames_por_solicitante(request):
    """Relatório de exames agrupados por médico solicitante."""
    from django.db import close_old_connections

    if request.method == 'POST':
        acao = (request.POST.get('acao') or '').strip()
        if acao == 'salvar_apelido':
            return _salvar_apelido_solicitante(request)
        return _salvar_metas_modalidade_solicitante(request)

    try:
        return _listar_exames_por_solicitante_get(request)
    except Exception:
        logger.exception(
            'listar_exames_por_solicitante empresa=%s',
            request.session.get('empresa_id'),
        )
        messages.error(
            request,
            'Não foi possível carregar o relatório (muitos exames ou tempo esgotado). '
            'Tente filtrar também solicitante/médico, reduzir o período ou use «Por página» menor.',
        )
        hoje = date.today()
        di_padrao, df_padrao = _periodo_filtro_padrao(hoje)
        di = _parse_data_filtro(request.GET.get('data_inicio')) or di_padrao
        df = _parse_data_filtro(request.GET.get('data_fim')) or df_padrao
        if di > df:
            di, df = df, di
        return render(
            request,
            'faturamento_medico/listar_exames_por_solicitante.html',
            {
                'grid_linhas': [],
                'cards_resumo': [],
                'incluir_lista_detalhada': False,
                'total_exames': 0,
                'valor_total_fmt': _moeda_br(0),
                'solicitantes_disponiveis': [],
                'sugestoes_apelido': [],
                'qtd_grafias_sem_apelido': 0,
                'medicos_disponiveis': [],
                'convenios_disponiveis': [],
                'status_disponiveis': [],
                'filtros': {
                    'data_inicio': di.isoformat(),
                    'data_fim': df.isoformat(),
                    'solicitante': [],
                    'medico': [],
                    'modalidade': _parse_modalidades_filtro(request),
                    'status_agendamento': [
                        s.strip()
                        for s in request.GET.getlist('status_agendamento')
                        if s and str(s).strip()
                    ],
                    'convenio': [],
                },
                'modalidades_opcoes': MODALIDADES_SOLICITANTE,
                'periodo_fmt': f'{di.strftime("%d/%m/%Y")} → {df.strftime("%d/%m/%Y")}',
                'periodo_multimes': False,
                'metas_modalidades_opcoes': METAS_MODALIDADES_SOLICITANTE,
                'redirect_qs': request.GET.urlencode(),
                'redirect_qs_sem_pagina': request.GET.urlencode(),
                'pagina_detalhe': None,
                'paginator_detalhe': None,
                'per_page_detalhe': 100,
            },
        )
    finally:
        close_old_connections()


def _listar_exames_por_solicitante_get(request):
    empresa_id = request.session.get('empresa_id')
    if empresa_id:
        qs_base = FaturamentoMedico.objects.filter(empresa_id=empresa_id)
    else:
        qs_base = FaturamentoMedico.objects.all()

    hoje = date.today()
    di_padrao, df_padrao = _periodo_filtro_padrao(hoje)
    di = _parse_data_filtro(request.GET.get('data_inicio')) or di_padrao
    df = _parse_data_filtro(request.GET.get('data_fim')) or df_padrao
    if di > df:
        di, df = df, di

    solicitantes_sel = [s.strip() for s in request.GET.getlist('solicitante') if s and str(s).strip()]
    medicos_sel = [s.strip() for s in request.GET.getlist('medico') if s and str(s).strip()]
    modalidades_sel = _parse_modalidades_filtro(request)
    status_agendamento_sel = [
        s.strip() for s in request.GET.getlist('status_agendamento') if s and str(s).strip()
    ]
    convenios_sel = [c.strip() for c in request.GET.getlist('convenio') if c and str(c).strip()]
    qs_periodo = qs_base.filter(data__gte=di, data__lte=df)

    status_disponiveis = sorted({
        (status or '').strip() or 'Não informado'
        for status in qs_periodo.values_list('status_agendamento', flat=True).distinct()
    }, key=str.lower)
    convenios_disponiveis = _listar_convenios_periodo(qs_periodo)

    freq_solicitante = defaultdict(int)
    for raw in qs_periodo.values_list('medico_solicitante', flat=True):
        nome = (raw or '').strip()
        if nome:
            freq_solicitante[nome] += 1

    grafia_para_apelido, apelido_info, qtd_auto_apelido = _preparar_apelidos_solicitante_periodo_ou_vazio(
        empresa_id,
        freq_solicitante.keys(),
        freq_solicitante,
        request=request,
    )

    if qtd_auto_apelido:
        messages.info(
            request,
            f'{qtd_auto_apelido} apelido(s) cadastrado(s) automaticamente '
            f'(solicitante com uma única grafia no RIS).',
        )
    mapa_solicitante, grupos_solicitante = _construir_grupos_solicitante(
        freq_solicitante.keys(),
        freq_solicitante,
        empresa_id=empresa_id,
        grafia_para_apelido=grafia_para_apelido,
        apelido_info=apelido_info,
    )
    solicitantes_disponiveis = [
        {
            'nome': nome,
            'variantes': info.get('variantes') or [],
            'qtd_variantes': info.get('qtd_variantes', 0),
            'tem_apelido': info.get('tem_apelido', False),
        }
        for nome, info in sorted(grupos_solicitante.items(), key=lambda x: x[0].lower())
    ]
    sugestoes_apelido = _sugerir_grupos_apelido(
        freq_solicitante.keys(),
        grafia_para_apelido,
        freq_solicitante,
    )
    qtd_grafias_sem_apelido = len({
        (raw or '').strip()
        for raw in freq_solicitante.keys()
        if (raw or '').strip() and (raw or '').strip() not in grafia_para_apelido
    })
    medicos_disponiveis = _listar_nomes_medico_periodo(qs_periodo)

    qs = _filtrar_por_status_agendamento(qs_periodo, status_agendamento_sel)
    qs = _filtrar_por_convenios(qs, convenios_sel)
    qs = _filtrar_por_solicitantes(qs, solicitantes_sel, grupos_solicitante)
    qs = _filtrar_por_medicos(qs, medicos_sel)

    qs = qs.order_by('-data', 'nome')
    codigos_modalidade = [codigo for codigo, _ in MODALIDADES_SOLICITANTE]
    labels_modalidade = dict(MODALIDADES_SOLICITANTE)
    periodo_multimes = _periodo_abrange_mais_de_um_mes(di, df)
    try:
        metas_map = _carregar_metas_solicitante(empresa_id)
    except Exception as exc:
        from django.db.utils import OperationalError, ProgrammingError

        if not isinstance(exc, (ProgrammingError, OperationalError)):
            raise
        from SaudeFinanceira.db_schema import capturar_erro_schema

        msg = capturar_erro_schema(exc, contexto='metas solicitante')
        logger.warning('Metas solicitante indisponíveis: %s', exc)
        metas_map = {}
        if msg:
            messages.warning(request, msg)

    grid_linhas = []
    incluir_lista_detalhada = bool(
        solicitantes_sel or medicos_sel or modalidades_sel or convenios_sel
    )
    ids_lotes_int = ids_lotes_internos(empresa_id) if empresa_id else set()
    cards_map = defaultdict(lambda: _novo_resumo_solicitante(codigos_modalidade, periodo_multimes))

    notas_por_data = {}
    paginator_detalhe = None
    pagina_detalhe = None
    per_page_detalhe = 100
    if incluir_lista_detalhada:
        try:
            per_page_detalhe = int((request.GET.get('per_page') or '100').strip())
        except (TypeError, ValueError):
            per_page_detalhe = 100
        per_page_detalhe = max(25, min(per_page_detalhe, 500))
        paginator_detalhe = Paginator(qs, per_page_detalhe)
        pagina_detalhe = paginator_detalhe.get_page(request.GET.get('page'))
        from faturamento_medico.services.vincular_nota_solicitante import (
            carregar_notas_por_data,
            notas_linha_para_json,
            resolver_notas_linha,
        )
        notas_por_data = carregar_notas_por_data(empresa_id, di, df)
        if paginator_detalhe.num_pages > 1:
            messages.info(
                request,
                (
                    f'Lista detalhada: {paginator_detalhe.count:,} exame(s) — '
                    f'página {pagina_detalhe.number} de {paginator_detalhe.num_pages}. '
                    'Use «Por página» e as páginas abaixo da tabela.'
                ).replace(',', '.'),
            )

    def _processar_faturamento_solicitante(faturamento, *, montar_grid: bool):
        raw_solicitante = (faturamento.medico_solicitante or '').strip()
        solicitante_apelido = _canonico_solicitante(
            faturamento.medico_solicitante,
            mapa_solicitante,
            grafia_para_apelido,
        )
        solicitante_linha = (
            solicitante_apelido
            or raw_solicitante
            or SOLICITANTE_NAO_INFORMADO
        )
        itens = list(faturamento.itens_servico.all())

        def _acumular_card(modalidade, valor):
            cod_mod = _normalizar_codigo_modalidade(modalidade)
            if not _modalidade_permitida(cod_mod, modalidades_sel):
                return
            chave_card = solicitante_apelido or solicitante_linha
            card = cards_map[chave_card]
            _acumular_modalidade_resumo(card, modalidade, valor, codigos_modalidade)
            if periodo_multimes and faturamento.data:
                chave_mes = (faturamento.data.year, faturamento.data.month)
                _acumular_modalidade_resumo(card['meses'][chave_mes], modalidade, valor, codigos_modalidade)

        def _registrar_linha(procedimento, modalidade, valor, item=None):
            if not _modalidade_permitida(_normalizar_codigo_modalidade(modalidade), modalidades_sel):
                return
            if not montar_grid:
                _acumular_card(modalidade, valor)
                return
            status_label, status_css = _status_linha_faturamento(
                faturamento, item, ids_internos=ids_lotes_int
            )
            status_ag_label, status_ag_css = _badge_status_agendamento(faturamento.status_agendamento)
            notas_vinculadas = []
            if notas_por_data is not None:
                try:
                    notas_vinculadas = resolver_notas_linha(
                        notas_por_data,
                        empresa_id,
                        faturamento.nome or '',
                        faturamento.data,
                        faturamento.nota_fiscal,
                    )
                except Exception:
                    logger.exception(
                        'resolver_notas_linha falhou faturamento_id=%s',
                        faturamento.pk,
                    )
                    notas_vinculadas = []
            valor_desconto_item = (
                item.valor_desconto if item is not None and item.valor_desconto else Decimal('0')
            )
            linha = {
                'data': faturamento.data,
                'data_fmt': faturamento.data.strftime('%d/%m/%Y') if faturamento.data else '-',
                'data_iso': faturamento.data.isoformat() if faturamento.data else '',
                'faturamento_id': faturamento.pk,
                'paciente': faturamento.nome or '-',
                'procedimento': procedimento,
                'modalidade': modalidade or '-',
                'status': status_label,
                'status_css': status_css,
                'status_agendamento': status_ag_label,
                'status_agendamento_css': status_ag_css,
                'valor': valor,
                'valor_fmt': _moeda_br(valor),
                'valor_desconto': valor_desconto_item,
                'solicitante': solicitante_linha,
                'medico': _rotulo_medico_faturamento(faturamento),
                'convenio': faturamento.convenio or '-',
                'notas_vinculadas': notas_vinculadas,
                'qtd_notas': len(notas_vinculadas),
                'notas_json': notas_linha_para_json(notas_vinculadas) if len(notas_vinculadas) > 1 else '',
            }
            linha['valor_desconto_efetivo'] = _valor_desconto_linha(linha)
            linha['valor_desconto_fmt'] = _moeda_br(linha['valor_desconto_efetivo'])
            grid_linhas.append(linha)

        if not itens:
            _registrar_linha(
                faturamento.servico or '-',
                _modalidade_faturamento_item(faturamento),
                faturamento.total or 0,
            )
            return
        for item in itens:
            valor_item = item.total if item.total is not None else (item.valor or 0)
            _registrar_linha(
                item.servico or '-',
                _modalidade_faturamento_item(faturamento, item),
                valor_item,
                item,
            )

    from django.db.models import prefetch_related_objects

    lote_cards: list = []
    for faturamento in qs.iterator(chunk_size=250):
        lote_cards.append(faturamento)
        if len(lote_cards) >= 250:
            prefetch_related_objects(lote_cards, 'itens_servico')
            for fat in lote_cards:
                _processar_faturamento_solicitante(fat, montar_grid=False)
            lote_cards = []
    if lote_cards:
        prefetch_related_objects(lote_cards, 'itens_servico')
        for fat in lote_cards:
            _processar_faturamento_solicitante(fat, montar_grid=False)

    if incluir_lista_detalhada and pagina_detalhe is not None:
        pks = [f.pk for f in pagina_detalhe.object_list]
        if pks:
            qs_pagina = qs.filter(pk__in=pks).order_by('-data', 'nome').prefetch_related('itens_servico')
            for faturamento in qs_pagina:
                _processar_faturamento_solicitante(faturamento, montar_grid=True)

    cards_resumo = []
    meses_periodo = _meses_no_periodo(di, df) if periodo_multimes else [(di.year, di.month)]
    for nome, dados in sorted(cards_map.items(), key=lambda x: (-x[1]['total'], x[0].lower())):
        card = {
            'nome': nome,
            'total': dados['total'],
            'valor_fmt': _moeda_br(dados['valor']),
            'variantes': grupos_solicitante.get(nome, {}).get('variantes', []),
            'qtd_variantes': grupos_solicitante.get(nome, {}).get('qtd_variantes', 0),
            'periodo_multimes': periodo_multimes,
            'metas_form': _metas_form_solicitante(nome, metas_map, grupos_solicitante),
            'metas_ref': _metas_solicitante_grupo(metas_map, nome, grupos_solicitante),
        }
        if periodo_multimes:
            meses_card = []
            metas_ref = card['metas_ref']
            for ano, mes in meses_periodo:
                dados_mes = dados['meses'].get((ano, mes))
                if not dados_mes and not metas_ref:
                    continue
                if not dados_mes:
                    dados_mes = {
                        'total': 0,
                        'valor': Decimal('0'),
                        'modalidades': {codigo: 0 for codigo in codigos_modalidade},
                        'outros': 0,
                    }
                realizado_mes = _realizado_por_modalidade(dados_mes)
                modalidades_mes = _montar_modalidades_card(
                    dados_mes, codigos_modalidade, labels_modalidade,
                )
                _enriquecer_modalidades_com_meta(modalidades_mes, realizado_mes, metas_ref)
                metas_list_mes = _lista_metas_from_dict(metas_ref, realizado_mes)
                meses_card.append({
                    'label': _rotulo_mes_ano(ano, mes),
                    'ano': ano,
                    'mes': mes,
                    'total': dados_mes['total'],
                    'valor_fmt': _moeda_br(dados_mes['valor']),
                    'modalidades': modalidades_mes,
                    'metas': metas_list_mes,
                    'resumo_metas': _resumo_metas_solicitante(metas_list_mes),
                })
            card['meses'] = meses_card
            card['modalidades'] = []
            card['metas'] = []
            card['resumo_metas'] = None
        else:
            ano, mes = di.year, di.month
            metas_ref = card['metas_ref']
            realizado_map = _realizado_por_modalidade(dados)
            modalidades = _montar_modalidades_card(
                dados, codigos_modalidade, labels_modalidade,
            )
            _enriquecer_modalidades_com_meta(modalidades, realizado_map, metas_ref)
            metas_list = _lista_metas_from_dict(metas_ref, realizado_map)
            card['modalidades'] = modalidades
            card['meses'] = []
            card['metas'] = metas_list
            card['resumo_metas'] = _resumo_metas_solicitante(metas_list)
            card['mes_label'] = _rotulo_mes_ano(ano, mes)
        cards_resumo.append(card)

    if solicitantes_sel:
        nomes_cards = {card['nome'] for card in cards_resumo}
        dados_vazio = _novo_resumo_solicitante(codigos_modalidade, periodo_multimes)
        for selecionado in solicitantes_sel:
            if selecionado in nomes_cards or selecionado == SOLICITANTE_NAO_INFORMADO:
                continue
            metas_ref = _metas_solicitante_grupo(metas_map, selecionado, grupos_solicitante)
            realizado_map = _realizado_por_modalidade(dados_vazio)
            modalidades = _montar_modalidades_card(
                dados_vazio, codigos_modalidade, labels_modalidade,
            )
            _enriquecer_modalidades_com_meta(modalidades, realizado_map, metas_ref)
            metas_list = _lista_metas_from_dict(metas_ref, realizado_map)
            card_vazio = {
                'nome': selecionado,
                'total': 0,
                'valor_fmt': _moeda_br(0),
                'variantes': grupos_solicitante.get(selecionado, {}).get('variantes', []),
                'qtd_variantes': grupos_solicitante.get(selecionado, {}).get('qtd_variantes', 0),
                'periodo_multimes': periodo_multimes,
                'metas_form': _metas_form_solicitante(selecionado, metas_map, grupos_solicitante),
                'metas_ref': metas_ref,
                'sem_exames': True,
            }
            if periodo_multimes:
                card_vazio['meses'] = []
                card_vazio['modalidades'] = []
                card_vazio['metas'] = []
                card_vazio['resumo_metas'] = None
            else:
                card_vazio['modalidades'] = modalidades
                card_vazio['meses'] = []
                card_vazio['metas'] = metas_list
                card_vazio['resumo_metas'] = _resumo_metas_solicitante(metas_list)
                card_vazio['mes_label'] = _rotulo_mes_ano(di.year, di.month)
            cards_resumo.append(card_vazio)

    cards_resumo.sort(key=lambda c: (-c['total'], c['nome'].lower()))

    if modalidades_sel:
        cards_resumo = [card for card in cards_resumo if card['total'] > 0]

    if incluir_lista_detalhada:
        totais_solicitante = {card['nome']: card['total'] for card in cards_resumo}
        grid_linhas.sort(key=lambda linha: (
            -totais_solicitante.get(linha['solicitante'], 0),
            -(linha['data'].toordinal() if linha['data'] else 0),
            linha['paciente'].lower(),
        ))
        valor_total = sum((cards_map[card['nome']]['valor'] for card in cards_resumo), Decimal('0'))
        total_exames = paginator_detalhe.count if paginator_detalhe is not None else len(grid_linhas)
    else:
        total_exames = sum(card['total'] for card in cards_resumo)
        valor_total = sum(cards_map[card['nome']]['valor'] for card in cards_resumo)

    qs_redirect = request.GET.copy()
    qs_redirect.pop('page', None)

    context = {
        'grid_linhas': grid_linhas,
        'cards_resumo': cards_resumo,
        'incluir_lista_detalhada': incluir_lista_detalhada,
        'total_exames': total_exames,
        'valor_total_fmt': _moeda_br(valor_total),
        'solicitantes_disponiveis': solicitantes_disponiveis,
        'sugestoes_apelido': sugestoes_apelido,
        'qtd_grafias_sem_apelido': qtd_grafias_sem_apelido,
        'medicos_disponiveis': medicos_disponiveis,
        'convenios_disponiveis': convenios_disponiveis,
        'status_disponiveis': status_disponiveis,
        'filtros': {
            'data_inicio': di.isoformat(),
            'data_fim': df.isoformat(),
            'solicitante': solicitantes_sel,
            'medico': medicos_sel,
            'modalidade': modalidades_sel,
            'status_agendamento': status_agendamento_sel,
            'convenio': convenios_sel,
        },
        'modalidades_opcoes': MODALIDADES_SOLICITANTE,
        'periodo_fmt': f'{di.strftime("%d/%m/%Y")} → {df.strftime("%d/%m/%Y")}',
        'periodo_multimes': periodo_multimes,
        'metas_modalidades_opcoes': METAS_MODALIDADES_SOLICITANTE,
        'redirect_qs': request.GET.urlencode(),
        'redirect_qs_sem_pagina': qs_redirect.urlencode(),
        'pagina_detalhe': pagina_detalhe,
        'paginator_detalhe': paginator_detalhe,
        'per_page_detalhe': per_page_detalhe,
    }
    return render(request, 'faturamento_medico/listar_exames_por_solicitante.html', context)


def dashboard_exames(request):
    """Dashboard de exames por convênio, totalizado por status de conferência."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return HttpResponse('Sessão expirada. Faça login novamente.')

    hoje = date.today()
    mes_param = (request.GET.get('mes') or '').strip()
    ano, mes = hoje.year, hoje.month
    if mes_param:
        try:
            partes = mes_param.split('-')
            if len(partes) == 2:
                ano = int(partes[0])
                mes = int(partes[1])
                if mes < 1 or mes > 12:
                    raise ValueError('mês inválido')
        except (TypeError, ValueError):
            messages.warning(request, 'Mês inválido; usando o mês atual.')

    convenios_sel = [c.strip() for c in request.GET.getlist('convenio') if c and str(c).strip()]

    from .dashboard_exames import montar_dashboard_exames

    dados = montar_dashboard_exames(empresa_id, ano, mes, convenios=convenios_sel)

    convenios_disponiveis = []
    from servicos_medicos.models import Convenio
    convenios_disponiveis = list(Convenio.objects.filter(empresa_id=empresa_id).order_by('nome'))
    if not convenios_disponiveis:
        convenios_disponiveis = [
            type('Conv', (), {'nome': n})()
            for n in (
                'CBSAUDE', 'PM', 'UNIMED', 'BRADESCO', 'GEAP', 'SAUDE CAIXA',
                'POSTAL SAUDE', 'FUSEX', 'LIFE EMPRESARIAL', 'CASSI', 'GCARD', 'PERSONAL NET',
            )
        ]

    def _fmt_card(card):
        card = dict(card)
        card['total_valor_fmt'] = _moeda_br(card['total_valor'])
        card['status_linhas'] = [
            {**linha, 'valor_fmt': _moeda_br(linha['valor'])}
            for linha in card['status_linhas']
        ]
        return card

    totais = dict(dados['totais_gerais'])
    totais['total_valor_fmt'] = _moeda_br(totais['total_valor'])
    totais['status_linhas'] = [
        {**linha, 'valor_fmt': _moeda_br(linha['valor'])}
        for linha in totais['status_linhas']
    ]

    params_listagem = [
        ('data_inicio', dados['data_inicio']),
        ('data_fim', dados['data_fim']),
    ]
    for conv in convenios_sel:
        params_listagem.append(('convenio', conv))

    params_diario = [('mes', f'{ano:04d}-{mes:02d}')]
    for conv in convenios_sel:
        params_diario.append(('convenio', conv))

    context = {
        'mes_filtro': f'{ano:04d}-{mes:02d}',
        'mes_label': dados['mes_label'],
        'data_inicio': dados['data_inicio'],
        'data_fim': dados['data_fim'],
        'convenios_disponiveis': convenios_disponiveis,
        'filtros': {'convenios': convenios_sel},
        'cards_convenio': [_fmt_card(c) for c in dados['cards']],
        'totais_gerais': totais,
        'url_listagem_mes': f"{reverse('faturamento_medico:ftlistar')}?{urlencode(params_listagem)}",
        'url_diario': f"{reverse('faturamento_medico:dashboard_exames_diario')}?{urlencode(params_diario)}",
    }
    return render(request, 'faturamento_medico/dashboard_exames.html', context)


def dashboard_exames_diario(request):
    """Visão diária: produção de conferência por data do log, convênio e usuário."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return HttpResponse('Sessão expirada. Faça login novamente.')

    from .dashboard_exames import montar_contexto_dashboard_producao

    context = montar_contexto_dashboard_producao(request, empresa_id)
    return render(request, 'faturamento_medico/dashboard_exames_diario.html', context)


@require_GET
def buscar_notas_vinculo_solicitante(request):
    """AJAX: candidatas à vinculação manual de NFSe na lista por solicitante."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'error': 'Empresa não selecionada.'}, status=400)
    from faturamento_medico.services.vincular_nota_solicitante import buscar_notas_para_vinculo

    data_exame = _parse_data_filtro(request.GET.get('data_exame'))
    notas = buscar_notas_para_vinculo(
        empresa_id,
        (request.GET.get('paciente') or '').strip(),
        data_exame,
        (request.GET.get('q') or '').strip(),
    )
    return JsonResponse({'notas': notas})


@require_POST
def vincular_nota_solicitante_faturamento(request):
    """AJAX: salva vínculo manual NFSe → faturamento (campo nota_fiscal, uma ou várias)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'error': 'Empresa não selecionada.'}, status=400)
    try:
        faturamento_id = int(request.POST.get('faturamento_id') or 0)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Parâmetros inválidos.'}, status=400)
    if not faturamento_id:
        return JsonResponse({'error': 'Informe o faturamento.'}, status=400)

    nota_ids: list[int] = []
    for raw in request.POST.getlist('nota_id'):
        try:
            nid = int(raw)
            if nid > 0:
                nota_ids.append(nid)
        except (TypeError, ValueError):
            continue
    if not nota_ids:
        try:
            nid = int(request.POST.get('nota_id') or 0)
            if nid:
                nota_ids = [nid]
        except (TypeError, ValueError):
            pass
    if not nota_ids:
        return JsonResponse({'error': 'Informe ao menos uma nota.'}, status=400)
    nota_ids = list(dict.fromkeys(nota_ids))

    from decimal import Decimal

    from notasfiscais.models import NotaFiscalServico
    from faturamento_medico.services.vincular_nota_solicitante import (
        gravar_numeros_notas_faturamento,
        notas_linha_para_json,
        serializar_nota_linha,
    )

    faturamento = get_object_or_404(FaturamentoMedico, pk=faturamento_id, empresa_id=empresa_id)
    notas = list(
        NotaFiscalServico.objects.filter(
            pk__in=nota_ids,
            empresa_id=empresa_id,
            data_cancelamento__isnull=True,
        )
    )
    if len(notas) != len(nota_ids):
        return JsonResponse({'error': 'Uma ou mais notas não foram encontradas.'}, status=404)
    ordem = {nid: i for i, nid in enumerate(nota_ids)}
    notas.sort(key=lambda n: ordem.get(n.pk, 999))

    from faturamento_medico.models import rotulo_caixa_acerto
    from faturamento_medico.services.pagamentos_acerto_caixa import (
        aplicar_caixa_acerto_ao_vincular_nota,
        aplicar_pagamentos_acerto_ao_vincular_nota,
        aplicar_pagamentos_acerto_vincular_varias_notas,
        serializar_pagamentos_json,
        texto_forma_pgto,
    )

    from faturamento_medico.services.contas_caixa_acerto import caixa_unico_filtro_acerto

    caixa_filtro_post = (request.POST.get('caixa_filtro') or '').strip()
    if not caixa_filtro_post:
        caixas_post = [
            str(c).strip()
            for c in request.POST.getlist('caixa_filtro')
            if str(c).strip()
        ]
        caixa_filtro_post = caixa_unico_filtro_acerto(empresa_id, caixas_post)

    numeros = [(n.numero_nota or '').strip() or str(n.pk) for n in notas]
    faturamento.nota_fiscal = gravar_numeros_notas_faturamento(numeros)
    faturamento.save(update_fields=['nota_fiscal'])
    if len(notas) == 1:
        pagamentos = aplicar_pagamentos_acerto_ao_vincular_nota(faturamento, notas[0])
        caixa_val = aplicar_caixa_acerto_ao_vincular_nota(
            faturamento, notas[0], caixa_filtro=caixa_filtro_post
        )
    else:
        pagamentos = aplicar_pagamentos_acerto_vincular_varias_notas(faturamento, notas)
        caixa_val = aplicar_caixa_acerto_ao_vincular_nota(
            faturamento, notas[0], caixa_filtro=caixa_filtro_post
        )
    forma_pgto = texto_forma_pgto(pagamentos)
    serializadas = [serializar_nota_linha(n, manual=True) for n in notas]
    total_nf = Decimal('0')
    for n in notas:
        v = n.valor_liquido if n.valor_liquido is not None else n.valor_bruto
        if v is not None:
            total_nf += Decimal(str(v))
    payload = {
        'ok': True,
        'nota': serializadas[0],
        'notas': serializadas,
        'qtd_notas': len(serializadas),
        'notas_json': notas_linha_para_json(serializadas) if len(serializadas) > 1 else '',
        'forma_pgto_acerto': forma_pgto,
        'pagamentos_acerto_json': serializar_pagamentos_json(pagamentos),
        'caixa_acerto': caixa_val,
        'caixa_acerto_rotulo': rotulo_caixa_acerto(caixa_val, empresa_id) if caixa_val else '',
        'marcado_acerto_caixa': bool(faturamento.marcado_acerto_caixa),
        'valor_nf_total': str(total_nf),
    }
    if len(serializadas) > 1:
        payload['nota_resumo'] = {
            'numero': ' + '.join(str(s.get('numero') or '') for s in serializadas),
            'valor_fmt': f'{total_nf:.2f}'.replace('.', ','),
            'valor_liquido': float(total_nf),
            'discriminacao': ' | '.join(
                (s.get('discriminacao') or '').strip()
                for s in serializadas
                if (s.get('discriminacao') or '').strip()
            ),
        }
    return JsonResponse(payload)


@require_POST
def desvincular_nota_solicitante_faturamento(request):
    """AJAX: remove vínculo manual NFSe → faturamento (limpa campo nota_fiscal)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'error': 'Empresa não selecionada.'}, status=400)
    try:
        faturamento_id = int(request.POST.get('faturamento_id') or 0)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Parâmetros inválidos.'}, status=400)
    if not faturamento_id:
        return JsonResponse({'error': 'Informe o faturamento.'}, status=400)

    faturamento = get_object_or_404(FaturamentoMedico, pk=faturamento_id, empresa_id=empresa_id)
    faturamento.nota_fiscal = ''
    faturamento.pagamentos_acerto_json = []
    faturamento.save(update_fields=['nota_fiscal', 'pagamentos_acerto_json'])
    return JsonResponse({'ok': True})


FUZZY_NOME_MIN_RATIO = 0.90


def _normalizar_nome_servico(texto):
    """Uppercase, sem acentos e espaços extras — para comparar nomes de procedimento."""
    if not texto:
        return ''
    t = unicodedata.normalize('NFKD', str(texto))
    t = ''.join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r'\s+', ' ', t.upper().strip())
    return t


def _nome_base_procedimento(texto):
    """Remove complemento entre parênteses (descrição longa no faturamento)."""
    base = _normalizar_nome_servico(texto)
    if '(' in base:
        base = base.split('(', 1)[0].strip()
    return base


def _similaridade_nome_procedimento(a, b):
    """
    Similaridade 0–1 entre dois nomes de procedimento.
    Compara texto completo e nome base (antes de parênteses).
    """
    candidatos_a = {_normalizar_nome_servico(a), _nome_base_procedimento(a)}
    candidatos_b = {_normalizar_nome_servico(b), _nome_base_procedimento(b)}
    candidatos_a.discard('')
    candidatos_b.discard('')
    if not candidatos_a or not candidatos_b:
        return 0.0
    melhor = 0.0
    for na in candidatos_a:
        for nb in candidatos_b:
            if na == nb:
                return 1.0
            melhor = max(melhor, SequenceMatcher(None, na, nb).ratio())
    return melhor


def _pool_precos_convenio(empresa_id, convenio_nome):
    """Carrega tabela de preços do convênio uma vez (lookup por código/nome)."""
    from servicos_medicos.models import TabelaPreco, Convenio

    conv_key = (convenio_nome or '').strip().upper()
    pool = {
        'tabelas': [],
        'por_codigo': {},
        'por_nome': {},
        'por_base': {},
    }
    if not empresa_id or not conv_key:
        return pool

    convenios = list(
        Convenio.objects.filter(empresa_id=empresa_id).filter(
            Q(nome__iexact=convenio_nome) | Q(nome__icontains=convenio_nome)
        )
    )
    if not convenios:
        convenios = [
            c for c in Convenio.objects.filter(empresa_id=empresa_id)
            if c.nome and c.nome.upper() in conv_key
        ]
    if not convenios:
        return pool

    tabelas = list(
        TabelaPreco.objects.filter(
        empresa_id=empresa_id,
        convenio__in=convenios,
    ).select_related('codigo_servico')
    )
    pool['tabelas'] = tabelas
    for tabela in tabelas:
        cod = (tabela.codigo_servico.codigo or '').strip().upper()
        if cod:
            pool['por_codigo'].setdefault(cod, tabela)
        nome = tabela.codigo_servico.servicos or ''
        nome_norm = _normalizar_nome_servico(nome)
        if nome_norm:
            pool['por_nome'].setdefault(nome_norm, tabela)
        nome_base = _nome_base_procedimento(nome)
        if nome_base:
            pool['por_base'].setdefault(nome_base, tabela)
    return pool


def _get_pool_precos(cache_precos, empresa_id, convenio_nome):
    conv_key = (convenio_nome or '').strip().upper()
    pool_key = ('__pool__', empresa_id, conv_key)
    if pool_key not in cache_precos:
        cache_precos[pool_key] = _pool_precos_convenio(empresa_id, convenio_nome)
    return cache_precos[pool_key]


def _buscar_tabela_por_nome_proximo(pool, descricao, min_ratio=FUZZY_NOME_MIN_RATIO):
    """Melhor TabelaPreco cujo nome do serviço atinge similaridade mínima."""
    if not (descricao or '').strip():
        return None, 0.0

    desc_norm = _normalizar_nome_servico(descricao)
    desc_base = _nome_base_procedimento(descricao)
    if desc_norm in pool['por_nome']:
        return pool['por_nome'][desc_norm], 1.0
    if desc_base in pool['por_base']:
        return pool['por_base'][desc_base], 1.0

    tokens = [t for t in re.split(r'\W+', desc_norm) if len(t) >= 4][:4]
    candidatos = pool['tabelas']
    if tokens:
        filtrados = []
        for tabela in candidatos:
            nome = _normalizar_nome_servico(tabela.codigo_servico.servicos or '')
            if any(tok in nome for tok in tokens):
                filtrados.append(tabela)
        if filtrados:
            candidatos = filtrados[:120]

    melhor_tabela = None
    melhor_ratio = 0.0
    for tabela in candidatos:
        nome = tabela.codigo_servico.servicos or ''
        ratio = _similaridade_nome_procedimento(descricao, nome)
        if ratio > melhor_ratio:
            melhor_ratio = ratio
            melhor_tabela = tabela
    if melhor_tabela is not None and melhor_ratio >= min_ratio:
        return melhor_tabela, melhor_ratio
    return None, melhor_ratio


def _buscar_tabela_por_nome_proximo_qs(qs, descricao, min_ratio=FUZZY_NOME_MIN_RATIO):
    """Compatibilidade: usa pool montado a partir de queryset."""
    pool = {
        'tabelas': list(qs.select_related('codigo_servico')),
        'por_codigo': {},
        'por_nome': {},
        'por_base': {},
    }
    for tabela in pool['tabelas']:
        cod = (tabela.codigo_servico.codigo or '').strip().upper()
        if cod:
            pool['por_codigo'].setdefault(cod, tabela)
        nome = tabela.codigo_servico.servicos or ''
        nome_norm = _normalizar_nome_servico(nome)
        if nome_norm:
            pool['por_nome'].setdefault(nome_norm, tabela)
        nome_base = _nome_base_procedimento(nome)
        if nome_base:
            pool['por_base'].setdefault(nome_base, tabela)
    return _buscar_tabela_por_nome_proximo(pool, descricao, min_ratio)


def _item_usa_contraste(com_contraste, descricao_servico, tipo_acomodacao=None):
    """
    Define se o preço da tabela deve ser o com contraste (preco_enfermaria).
    Prioridade: flag do item > texto do procedimento > legado apartamento/enfermaria.
    """
    if com_contraste is not None:
        return bool(com_contraste)
    desc = (descricao_servico or '').lower()
    if any(m in desc for m in ('com contraste', 'c/ contraste', 'c/contraste')):
        return True
    if any(m in desc for m in ('sem contraste', 's/ contraste', 's/contraste')):
        return False
    tipo = (tipo_acomodacao or '').strip().lower()
    if tipo == 'apartamento':
        return False
    if tipo == 'enfermaria':
        return True
    return False


def _preco_tabela_para_item(tabela, com_contraste, descricao_servico, tipo_acomodacao=None):
    usa_contraste = _item_usa_contraste(com_contraste, descricao_servico, tipo_acomodacao)
    return tabela.preco_enfermaria if usa_contraste else tabela.preco_apartamento


def _resolver_preco_tabela(
    empresa_id,
    convenio_nome,
    codigo_servico,
    descricao_servico,
    tipo_acomodacao,
    cache_precos,
    *,
    com_contraste=None,
):
    """
    Resolve preço da TabelaPreco para um item.
    preco_apartamento = sem contraste; preco_enfermaria = com contraste.
    Retorna (preco Decimal|None, codigo_encontrado, descricao_encontrada).
    """
    from servicos_medicos.models import TabelaPreco

    conv_key = (convenio_nome or '').strip().upper()
    cod = (codigo_servico or '').strip().upper()
    desc = (descricao_servico or '').strip().upper()
    usa_contraste = _item_usa_contraste(com_contraste, descricao_servico, tipo_acomodacao)
    cache_key = (conv_key, cod, desc, usa_contraste)
    if cache_key in cache_precos:
        return cache_precos[cache_key]

    resultado = (None, '', '')
    if not empresa_id or not conv_key:
        cache_precos[cache_key] = resultado
        return resultado

    pool = _get_pool_precos(cache_precos, empresa_id, convenio_nome)
    if not pool['tabelas']:
        cache_precos[cache_key] = resultado
        return resultado

    tabela = None
    if cod:
        tabela = pool['por_codigo'].get(cod)
    if tabela is None and desc:
        desc_norm = _normalizar_nome_servico(descricao_servico)
        tabela = pool['por_nome'].get(desc_norm) or pool['por_base'].get(_nome_base_procedimento(descricao_servico))
    if tabela is None and desc:
        tabela, _ratio = _buscar_tabela_por_nome_proximo(pool, descricao_servico)

    if tabela is None:
        cache_precos[cache_key] = resultado
        return resultado

    preco = _preco_tabela_para_item(tabela, com_contraste, descricao_servico, tipo_acomodacao)
    resultado = (
        Decimal(str(preco or 0)),
        (tabela.codigo_servico.codigo or ''),
        (tabela.codigo_servico.servicos or ''),
    )
    cache_precos[cache_key] = resultado
    return resultado


def verificar_corrigir_precos(request):
    """
    Filtra procedimentos por período e convênio, compara valor atual x tabela
    e permite aplicar o preço correto nos itens selecionados.
    """
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    try:
        empresa_id = int(empresa_id)
    except (TypeError, ValueError):
        messages.error(request, 'Empresa inválida na sessão.')
        return redirect('faturamento_medico:ftlistar')

    from servicos_medicos.models import Convenio

    convenios_disponiveis = list(
        Convenio.objects.filter(empresa_id=empresa_id).order_by('nome')
    )

    hoje = date.today()
    data_inicio = request.GET.get('data_inicio') or request.POST.get('data_inicio')
    data_fim = request.GET.get('data_fim') or request.POST.get('data_fim')
    convenio = (request.GET.get('convenio') or request.POST.get('convenio') or '').strip()
    procedimento = (request.GET.get('procedimento') or request.POST.get('procedimento') or '').strip()
    status_conferencia = (request.GET.get('status_conferencia') or request.POST.get('status_conferencia') or '').strip()
    so_divergentes = (request.GET.get('so_divergentes') or request.POST.get('so_divergentes') or '') == '1'

    if not data_inicio:
        data_inicio = hoje.replace(day=1).strftime('%Y-%m-%d')
    if not data_fim:
        proximo_mes = hoje.replace(day=28) + timedelta(days=4)
        data_fim = (proximo_mes - timedelta(days=proximo_mes.day)).strftime('%Y-%m-%d')

    # Aplicar preços selecionados
    if request.method == 'POST' and request.POST.get('acao') == 'aplicar':
        ids = request.POST.getlist('itens_selecionados')
        if not ids:
            messages.warning(request, 'Selecione ao menos um procedimento para corrigir.')
        else:
            cache_precos = {}
            corrigidos = 0
            sem_preco = 0
            faturamentos_atualizar = set()
            itens = (
                ItemServico.objects
                .select_related('faturamento')
                .filter(pk__in=ids, faturamento__empresa_id=empresa_id)
            )
            for item in itens:
                fat = item.faturamento
                preco, cod_tab, _desc = _resolver_preco_tabela(
                    empresa_id,
                    fat.convenio,
                    item.codigo_servico,
                    item.servico,
                    fat.apartamento_enfermaria,
                    cache_precos,
                    com_contraste=item.com_contraste,
                )
                if preco is None:
                    sem_preco += 1
                    continue
                item.valor = preco
                if cod_tab and not (item.codigo_servico or '').strip():
                    item.codigo_servico = cod_tab
                item.save()
                faturamentos_atualizar.add(fat.id)
                corrigidos += 1

            for fat_id in faturamentos_atualizar:
                try:
                    FaturamentoMedico.objects.get(pk=fat_id).atualizar_total()
                except FaturamentoMedico.DoesNotExist:
                    pass

            if corrigidos:
                messages.success(
                    request,
                    f'{corrigidos} procedimento(s) atualizado(s): valor, total e valor pago '
                    f'ajustados ao preço da tabela.',
                )
            if sem_preco:
                messages.warning(request, f'{sem_preco} item(ns) sem preço correspondente na tabela.')

        qs = urlencode({
            'data_inicio': data_inicio,
            'data_fim': data_fim,
            'convenio': convenio,
            'procedimento': procedimento,
            'status_conferencia': status_conferencia,
            'so_divergentes': '1' if so_divergentes else '',
        })
        return redirect(f"{reverse('faturamento_medico:verificar_corrigir_precos')}?{qs}")

    linhas = []
    resumo = {
        'total': 0,
        'ok': 0,
        'divergente': 0,
        'sem_preco': 0,
        'valor_atual': Decimal('0'),
        'valor_tabela': Decimal('0'),
    }

    if convenio:
        faturamentos = (
            FaturamentoMedico.objects
            .filter(empresa_id=empresa_id)
            .exclude(_q_status_agendamento_cancelados())
            .filter(data__gte=data_inicio, data__lte=data_fim)
            .filter(_q_convenio_filtro(convenio))
            .prefetch_related('itens_servico')
            .order_by('data', 'nome')
        )

        cache_precos = {}
        for fat in faturamentos:
            for item in fat.itens_servico.all():
                if procedimento and procedimento.lower() not in (item.servico or '').lower():
                    continue

                status_label, _status_css = item.status_conferencia_badge()
                if status_conferencia and status_label != status_conferencia:
                    continue

                valor_atual = Decimal(str(item.valor or 0))
                preco, cod_tab, desc_tab = _resolver_preco_tabela(
                    empresa_id,
                    fat.convenio,
                    item.codigo_servico,
                    item.servico,
                    fat.apartamento_enfermaria,
                    cache_precos,
                    com_contraste=item.com_contraste,
                )
                if preco is None:
                    situacao = 'SEM PRECO'
                    css = 'warning'
                    diferenca = None
                    valor_esperado = None
                    pode_corrigir = False
                else:
                    valor_esperado = preco
                    diferenca = valor_atual - preco
                    if abs(diferenca) < Decimal('0.01'):
                        situacao = 'OK'
                        css = 'success'
                        pode_corrigir = False
                    else:
                        situacao = 'DIVERGENTE'
                        css = 'danger'
                        pode_corrigir = True

                if so_divergentes and situacao == 'OK':
                    continue

                if situacao == 'SEM PRECO':
                    resumo['sem_preco'] += 1
                elif situacao == 'OK':
                    resumo['ok'] += 1
                else:
                    resumo['divergente'] += 1

                if valor_esperado is not None:
                    resumo['valor_tabela'] += valor_esperado

                resumo['total'] += 1
                resumo['valor_atual'] += valor_atual
                linhas.append({
                    'item': item,
                    'faturamento': fat,
                    'valor_atual': valor_atual,
                    'valor_esperado': valor_esperado,
                    'diferenca': diferenca,
                    'situacao': situacao,
                    'situacao_css': css,
                    'status_conferencia': status_label,
                    'status_conferencia_css': _status_css,
                    'pode_corrigir': pode_corrigir,
                    'codigo_tabela': cod_tab,
                    'descricao_tabela': desc_tab,
                })

    context = {
        'linhas': linhas,
        'resumo': resumo,
        'convenios_disponiveis': convenios_disponiveis,
        'filtros': {
            'data_inicio': data_inicio,
            'data_fim': data_fim,
            'convenio': convenio,
            'procedimento': procedimento,
            'status_conferencia': status_conferencia,
            'so_divergentes': so_divergentes,
        },
        'status_conferencia_choices': ItemServico.STATUS_CONFERENCIA_CHOICES,
    }
    return render(request, 'faturamento_medico/verificar_corrigir_precos.html', context)


def criar_faturamento(request):
    """Cria um novo faturamento médico"""
    logger.info("Iniciando criar_faturamento")
    empresa_id = request.session.get('empresa_id')
    logger.info(f"Empresa ID da sessão: {empresa_id}")
    if not empresa_id:
        logger.warning("Empresa não encontrada na sessão")
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    if request.method == 'POST':
        logger.info("Método POST detectado")
        form = FaturamentoMedicoForm(request.POST, request.FILES, empresa_id=empresa_id)
        logger.info(f"Form criado: {form}")
        if form.is_valid():
            logger.info("Form é válido")

            # Processar arquivos com Gemini se foram enviados
            documentos_gemini = request.FILES.getlist('documentos_gemini')
            documento_upload = request.FILES.get('documento_upload')
            dados_gemini = {}

            # Processar documento_upload se enviado
            if documento_upload:
                logger.info("Processando documento_upload com Gemini")
                dados_gemini = processar_arquivos_com_gemini([documento_upload])
                logger.info(f"Dados extraídos do documento_upload: {dados_gemini}")

            # Processar documentos_gemini adicionais se enviados
            elif documentos_gemini:
                logger.info(f"Processando {len(documentos_gemini)} arquivos com Gemini")
                dados_gemini = processar_arquivos_com_gemini(documentos_gemini)
                logger.info(f"Dados extraídos do Gemini: {dados_gemini}")

            faturamento = form.save(commit=False)
            faturamento.empresa_id = empresa_id

            # Preencher campos com dados do Gemini se disponíveis
            if dados_gemini.get('nome'):
                faturamento.nome = dados_gemini['nome']
            if dados_gemini.get('carteirinha'):
                faturamento.carteirinha = dados_gemini['carteirinha']
            if dados_gemini.get('guia'):
                faturamento.guia = dados_gemini['guia']
            if dados_gemini.get('numero_guia_lancada'):
                faturamento.numero_guia_lancada = dados_gemini['numero_guia_lancada']
            if dados_gemini.get('data_autorizacao'):
                # Tentar converter data se possível
                try:
                    from datetime import datetime
                    faturamento.data_autorizacao = datetime.strptime(dados_gemini['data_autorizacao'], '%d/%m/%Y').date()
                except:
                    pass
            if dados_gemini.get('data_internacao_cirurgia'):
                # Tentar converter data se possível
                try:
                    from datetime import datetime
                    faturamento.data = datetime.strptime(dados_gemini['data_internacao_cirurgia'], '%d/%m/%Y').date()
                except:
                    pass
            if dados_gemini.get('local'):
                faturamento.local = dados_gemini['local']
            if dados_gemini.get('medico'):
                faturamento.medico = dados_gemini['medico']
            if dados_gemini.get('anestesista'):
                faturamento.anestesista = dados_gemini['anestesista']
            if dados_gemini.get('convenio'):
                faturamento.convenio = dados_gemini['convenio']
            if dados_gemini.get('apartamento_enfermaria'):
                faturamento.apartamento_enfermaria = dados_gemini['apartamento_enfermaria']
            if dados_gemini.get('urgencia'):
                faturamento.urgencia = dados_gemini['urgencia']

            faturamento.save()
            logger.info(f"Faturamento salvo: {faturamento.id}")

            # Criar itens de serviço baseados nos dados do Gemini
            if dados_gemini.get('servicos'):
                for servico in dados_gemini['servicos']:
                    ItemServico.objects.create(
                        faturamento=faturamento,
                        servico=servico.get('descricao', ''),
                        codigo_servico=servico.get('codigo', ''),
                        valor=servico.get('valor_unitario', 0),
                        qt=servico.get('quantidade', 1)
                    )

            # Anexar documentos processados
            documentos_para_anexar = []
            if documento_upload:
                documentos_para_anexar.append(documento_upload)
            documentos_para_anexar.extend(documentos_gemini)

            for documento in documentos_para_anexar:
                DocumentoAnexado.objects.create(
                    faturamento=faturamento,
                    arquivo=documento,
                    nome=f"Documento Gemini - {documento.name}",
                    descricao="Documento processado com Gemini para extração de dados"
                )

            # Adicionar mensagem de sucesso específica se Gemini foi usado
            if documentos_gemini and dados_gemini:
                messages.success(request, f'Faturamento médico criado com sucesso! {len(documentos_gemini)} documento(s) processado(s) com Gemini.')
            else:
                messages.success(request, 'Faturamento médico criado com sucesso!')
            return _redirect_ftlistar_com_filtros_sessao(request)
        else:
            logger.warning(f"Form inválido: {form.errors}")
    else:
        logger.info("Método GET detectado")
        initial_data = {
            'data_autorizacao': timezone.now().date(),
            'data': timezone.now().date(),
        }
        form = FaturamentoMedicoForm(empresa_id=empresa_id, initial=initial_data)

    context = {
        'form': form,
        'titulo': 'Criar Faturamento Médico'
    }

    logger.info("Renderizando template form.html")
    return render(request, 'faturamento_medico/form.html', context)


@require_POST
def clonar_faturamento_view(request, pk):
    """Duplica um lançamento (paciente/atendimento) para editar convênio, itens, guia etc."""
    empresa_id = request.session.get('empresa_id')
    qs = FaturamentoMedico.objects.prefetch_related('itens_servico')
    if empresa_id:
        qs = qs.filter(empresa_id=empresa_id)
    origem = get_object_or_404(qs, pk=pk)

    from faturamento_medico.services.clonar_faturamento import clonar_faturamento

    novo = clonar_faturamento(origem)
    messages.success(
        request,
        f'Lançamento clonado (#{origem.pk} → #{novo.pk}). '
        'Ajuste convênio, procedimentos, guia e NF no lançamento novo.',
    )
    return redirect('faturamento_medico:editar', pk=novo.pk)


def _url_voltar_faturamento(request, *, padrao=None):
    voltar = (request.GET.get('next') or request.POST.get('voltar') or '').strip()
    if voltar.startswith('/'):
        return voltar
    ref = (request.META.get('HTTP_REFERER') or '').strip()
    if ref:
        return ref
    return padrao or reverse('faturamento_medico:ftlistar')


def editar_faturamento(request, pk):
    """Edita um faturamento médico existente"""
    faturamento = get_object_or_404(
        FaturamentoMedico.objects.prefetch_related(
            'documentos_anexados',
            'itens_servico',
            'lancamentos_anestesista',
        ),
        pk=pk,
    )
    empresa_id = request.session.get('empresa_id')
    voltar = _url_voltar_faturamento(request)

    if request.method == 'POST':
        form = FaturamentoMedicoForm(request.POST, instance=faturamento, empresa_id=empresa_id)
        if form.is_valid():
            form.save()
            messages.success(request, 'Faturamento médico atualizado com sucesso!')
            voltar_post = (request.POST.get('voltar') or '').strip()
            if voltar_post.startswith('/'):
                return redirect(voltar_post)
            return _redirect_ftlistar_com_filtros_sessao(request)
    else:
        form = FaturamentoMedicoForm(instance=faturamento, empresa_id=empresa_id)

    from django.db.models import Sum
    total_anestesista = (
        faturamento.lancamentos_anestesista.aggregate(t=Sum('valor'))['t'] or 0
    )

    context = {
        'form': form,
        'faturamento': faturamento,
        'titulo': 'Editar Faturamento Médico',
        'total_anestesista': total_anestesista,
        'voltar': voltar,
    }

    return render(request, 'faturamento_medico/form.html', context)


def editar_documentacao_faturamento(request, pk):
    """Altera protocolo, lote, guia lançada, nota fiscal, código relatório e anestesista."""
    empresa_id = request.session.get('empresa_id')
    qs = FaturamentoMedico.objects.all()
    if empresa_id:
        qs = qs.filter(empresa_id=empresa_id)
    faturamento = get_object_or_404(
        qs.prefetch_related('documentos_anexados'),
        pk=pk,
    )

    voltar = (request.GET.get('next') or request.POST.get('voltar') or '').strip()
    if not voltar:
        voltar = request.META.get('HTTP_REFERER') or reverse('faturamento_medico:ftlistar')

    if request.method == 'POST':
        form = FaturamentoDocumentacaoForm(request.POST, instance=faturamento)
        if form.is_valid():
            form.save()
            messages.success(request, 'Documentação atualizada com sucesso!')
            if voltar.startswith('/'):
                return redirect(voltar)
            return _redirect_ftlistar_com_filtros_sessao(request)
    else:
        form = FaturamentoDocumentacaoForm(instance=faturamento)

    context = {
        'form': form,
        'faturamento': faturamento,
        'titulo': 'Documentação e fechamento',
        'voltar': voltar,
    }
    return render(request, 'faturamento_medico/editar_documentacao.html', context)


def excluir_faturamento(request, pk):
    """Exclui um faturamento médico e seus itens vinculados."""
    empresa_id = request.session.get('empresa_id')
    qs = FaturamentoMedico.objects.all()
    if empresa_id:
        qs = qs.filter(empresa_id=empresa_id)
    faturamento = get_object_or_404(qs, pk=pk)

    if request.method == 'POST':
        nome = faturamento.nome or f'#{faturamento.pk}'
        # Itens e documentos são removidos por CASCADE
        faturamento.delete()
        messages.success(request, f'Faturamento médico "{nome}" excluído com sucesso!')
        return _redirect_ftlistar_com_filtros_sessao(request)

    context = {
        'faturamento': faturamento,
        'titulo': 'Confirmar Exclusão',
    }
    return render(request, 'faturamento_medico/confirmar_exclusao.html', context)


def detalhes_faturamento(request, pk):
    """Exibe detalhes de um faturamento médico"""
    faturamento = get_object_or_404(FaturamentoMedico, pk=pk)

    context = {
        'faturamento': faturamento,
    }

    return render(request, 'faturamento_medico/detalhes.html', context)


def exportar_excel(request):
    """Exporta faturamentos filtrados para Excel (conferência: 1 linha por procedimento)."""
    empresa_id = request.session.get('empresa_id')
    if empresa_id:
        faturamentos = (
            FaturamentoMedico.objects
            .filter(empresa_id=empresa_id)
            .prefetch_related('itens_servico')
            .order_by('-data', 'nome')
        )
    else:
        faturamentos = FaturamentoMedico.objects.none()

    filtros = _filtros_listagem_faturamento(request, use_session_fallback=True)
    faturamentos = _aplicar_filtros_faturamento_qs(faturamentos, filtros, empresa_id=empresa_id)
    nome = filtros['nome']
    guia = filtros['guia']
    anestesista = filtros['anestesista']
    status = filtros['status']
    status_conferencia = filtros['status_conferencia']
    lote = filtros['lote']
    data_inicio = filtros['data_inicio']
    data_fim = filtros['data_fim']
    convenios = filtros['convenios']
    codigo_relatorio = filtros['codigo_relatorio']
    modalidades_sel = filtros.get('modalidades') or []

    # Cache preços para status de conferência
    precos_por_codigo = set()
    precos_por_descricao = set()
    if empresa_id:
        from servicos_medicos.models import TabelaPreco
        for t in (
            TabelaPreco.objects
            .filter(empresa_id=empresa_id)
            .select_related('codigo_servico', 'convenio')
        ):
            conv = (t.convenio.nome or '').strip().upper()
            cod = (t.codigo_servico.codigo or '').strip().upper()
            desc = (t.codigo_servico.servicos or '').strip().upper()
            if conv and cod:
                precos_por_codigo.add((conv, cod))
            if conv and desc:
                precos_por_descricao.add((conv, desc))

    def _tem_preco(faturamento, item):
        if not item:
            return False
        valor = item.total if item.total is not None else item.valor
        if valor is None or valor == 0:
            return False
        conv = (faturamento.convenio or '').strip().upper()
        cod = (item.codigo_servico or '').strip().upper()
        desc = (item.servico or '').strip().upper()
        if cod and (conv, cod) in precos_por_codigo:
            return True
        if desc and (conv, desc) in precos_por_descricao:
            return True
        return False

    wb = Workbook()
    ws = wb.active
    ws.title = "Conferencia"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="2B4B7C", end_color="2B4B7C", fill_type="solid")
    empresa_font = Font(bold=True, size=14)
    empresa_fill = PatternFill(start_color="E6E6FA", end_color="E6E6FA", fill_type="solid")

    if empresa_id:
        try:
            empresa = Empresa.objects.get(id=empresa_id)
            empresa_info = f"{empresa.razao} - CNPJ: {empresa.cnpj}"
        except Empresa.DoesNotExist:
            empresa_info = f"Empresa ID: {empresa_id}"
    else:
        empresa_info = "Empresa não identificada"

    ws.cell(row=1, column=1).value = empresa_info
    ws.cell(row=1, column=1).font = empresa_font
    ws.cell(row=1, column=1).fill = empresa_fill

    ws.cell(row=3, column=1).value = "RELATÓRIO DE CONFERÊNCIA - FATURAMENTO MÉDICO"
    ws.cell(row=3, column=1).font = Font(bold=True, size=16)
    ws.cell(row=4, column=1).value = f"Gerado em: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
    ws.cell(row=4, column=1).font = Font(italic=True)

    filtros_excel = []
    if nome:
        filtros_excel.append(f"Nome: {nome}")
    if guia:
        filtros_excel.append(f"Guia: {guia}")
    if codigo_relatorio:
        filtros_excel.append(f"Código Relatório: {codigo_relatorio}")
    if anestesista:
        filtros_excel.append(f"Anestesista: {anestesista}")
    if data_inicio:
        filtros_excel.append(f"Data início: {data_inicio}")
    if data_fim:
        filtros_excel.append(f"Data fim: {data_fim}")
    if convenios:
        filtros_excel.append(f"Convênios: {', '.join(convenios)}")
    if status:
        filtros_excel.append(f"Status: {status}")
    if status_conferencia:
        filtros_excel.append(f"Status Conferência: {', '.join(_normalizar_status_conferencia_filtro(status_conferencia))}")
    if lote == '__sem__':
        filtros_excel.append("Lote: Sem lote")
    elif lote:
        filtros_excel.append(f"Lote: {lote}")
    if modalidades_sel:
        filtros_excel.append(f"Modalidade: {', '.join(modalidades_sel)}")
    ws.cell(row=5, column=1).value = (
        "Filtros: " + ("; ".join(filtros_excel) if filtros_excel else "nenhum")
    )
    ws.cell(row=5, column=1).font = Font(italic=True)

    # Colunas alinhadas ao modelo RIS/agenda + campos do banco para conferência
    headers = [
        # Conferência (grid)
        'ID Faturamento',
        'ID Item',
        'Data',
        'Paciente',
        'Nome Associado',
        'Procedimento',
        'Modalidade',
        'Com Contraste',
        'Valor Item',
        'QT',
        'Percentual',
        'Total Item',
        'Conferido',
        'Status Conferencia',
        # Origem agenda / faturamento
        'Unidade/Local',
        'Carteirinha (CNS)',
        'CPF',
        'Prioridade',
        'Horario Inicio',
        'Horario Fim',
        'Horario',
        'Status Agendamento',
        'Motivo Cancelamento/Desistencia/Delecao',
        'Convenio (Viabilidade)',
        'Tag',
        'Agendado Via',
        'Lote',
        'Guia',
        'Codigo Servico Item',
        'Porte Item',
        'Medico',
        'Medico Solicitante',
        'Tecnico',
        'Check-in Por',
        'Agendado Por',
        'Anestesista',
        'Receber Por',
        'Apartamento/Enfermaria',
        'Urgencia',
        'Indicacao Clinica',
        'Descricao',
        'Data Autorizacao',
        'Guia Lancada',
        'Numero Guia Lancada',
        'Nota Fiscal',
        'Codigo Relatorio',
        'Status Faturamento',
        'Codigo Fechamento',
        'Data Fechamento',
        'Percentual Imposto',
        'Valor Imposto',
        'Percentual Comissao',
        'Valor Comissao',
        'Total Faturamento',
        'Observacao',
        'Data Criacao',
        'Data Atualizacao',
    ]

    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=7, column=col_num)
        cell.value = header
        cell.font = header_font
        cell.fill = header_fill

    row_num = 8
    ids_lotes_int = ids_lotes_internos(empresa_id) if empresa_id else set()
    for faturamento in faturamentos:
        itens = list(faturamento.itens_servico.all())
        if not itens:
            status_label, _ = _status_linha_faturamento(
                faturamento, ids_internos=ids_lotes_int
            )
            if not _status_conferencia_linha_aceita(status_label, status_conferencia):
                continue
            mod_linha = _modalidade_faturamento_item(faturamento)
            if not _modalidade_permitida(mod_linha, modalidades_sel):
                continue
            itens = [None]
        else:
            itens_filtrados = []
            for item in itens:
                status_label, _ = _status_linha_faturamento(
                    faturamento, item, ids_internos=ids_lotes_int
                )
                if not _status_conferencia_linha_aceita(status_label, status_conferencia):
                    continue
                mod_item = _modalidade_faturamento_item(faturamento, item)
                if not _modalidade_permitida(mod_item, modalidades_sel):
                    continue
                itens_filtrados.append(item)
            if not itens_filtrados:
                continue
            itens = itens_filtrados

        for item in itens:
            if item is not None:
                status_label, _ = _status_linha_faturamento(
                    faturamento, item, ids_internos=ids_lotes_int
                )
                conferido = 'Sim' if item.conferido else 'Não'
                procedimento = item.servico or ''
                modalidade = item.modalidade or ''
                com_contraste = 'Sim' if item.com_contraste else 'Não'
                valor_item = float(item.valor) if item.valor is not None else 0
                qt = item.qt or 1
                percentual = float(item.percentual) if item.percentual is not None else 1
                total_item = float(item.total) if item.total is not None else 0
                codigo_item = item.codigo_servico or ''
                porte_item = item.porte or ''
                item_id = item.id
            else:
                if not (faturamento.guia or '').strip():
                    status_label = 'FALTA DE GUIA'
                elif not faturamento.total:
                    status_label = 'FALTA DE VALOR NA TABELA'
                else:
                    status_label = 'PENDENTE'
                conferido = 'Não'
                procedimento = faturamento.servico or ''
                modalidade = ''
                com_contraste = 'Sim' if 'contraste' in (procedimento or '').lower() else 'Não'
                valor_item = float(faturamento.valor) if faturamento.valor else 0
                qt = faturamento.qt or 1
                percentual = 1
                total_item = float(faturamento.total) if faturamento.total else 0
                codigo_item = faturamento.codigo_servico or ''
                porte_item = faturamento.porte or ''
                item_id = ''

            valores = [
                faturamento.id,
                item_id,
                faturamento.data.strftime('%d/%m/%Y') if faturamento.data else '',
                faturamento.nome or '',
                faturamento.nome_associado or faturamento.nome or '',
                procedimento,
                modalidade,
                com_contraste,
                valor_item,
                qt,
                percentual,
                total_item,
                conferido,
                status_label,
                faturamento.local or '',
                faturamento.carteirinha or '',
                faturamento.cpf or '',
                faturamento.prioridade or '',
                faturamento.horario_inicio or '',
                faturamento.horario_fim or '',
                faturamento.horario or '',
                faturamento.status_agendamento or '',
                faturamento.motivo_cancelamento or '',
                faturamento.convenio or '',
                faturamento.tag or '',
                faturamento.agendado_via or '',
                faturamento.lote or '',
                faturamento.guia or '',
                codigo_item,
                porte_item,
                faturamento.medico or '',
                faturamento.medico_solicitante or '',
                faturamento.tecnico or '',
                faturamento.checkin_por or '',
                faturamento.agendado_por or '',
                faturamento.anestesista or '',
                faturamento.receber_por or '',
                faturamento.apartamento_enfermaria or '',
                faturamento.urgencia or '',
                faturamento.indicacao_clinica or '',
                faturamento.descricao or '',
                faturamento.data_autorizacao.strftime('%d/%m/%Y') if faturamento.data_autorizacao else '',
                faturamento.guia_lancada or '',
                faturamento.numero_guia_lancada or '',
                faturamento.nota_fiscal or '',
                faturamento.codigo_relatorio or '',
                faturamento.status or '',
                faturamento.codigo_fechamento or '',
                faturamento.data_fechamento.strftime('%d/%m/%Y') if faturamento.data_fechamento else '',
                float(faturamento.percentual_imposto or 0),
                float(faturamento.valor_imposto or 0),
                float(faturamento.percentual_comissao or 0),
                float(faturamento.valor_comissao or 0),
                float(faturamento.total) if faturamento.total else 0,
                faturamento.observacao or '',
                faturamento.data_criacao.strftime('%d/%m/%Y %H:%M') if faturamento.data_criacao else '',
                faturamento.data_atualizacao.strftime('%d/%m/%Y %H:%M') if faturamento.data_atualizacao else '',
            ]

            for col_num, valor in enumerate(valores, 1):
                ws.cell(row=row_num, column=col_num).value = valor
            row_num += 1

    for column in ws.columns:
        max_length = 0
        column_letter = column[0].column_letter
        for cell in column:
            try:
                max_length = max(max_length, len(str(cell.value)) if cell.value is not None else 0)
            except Exception:
                pass
        ws.column_dimensions[column_letter].width = min(max_length + 2, 40)

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = (
        f'attachment; filename=conferencia_faturamento_{datetime.now().strftime("%Y%m%d_%H%M%S")}.xlsx'
    )
    wb.save(response)
    return response


def anexar_documento(request, pk):
    """View para anexar documentos a um faturamento"""
    faturamento = get_object_or_404(FaturamentoMedico, pk=pk)

    if request.method == 'POST':
        form = DocumentoAnexadoForm(request.POST, request.FILES)
        if form.is_valid():
            documento = form.save(commit=False)
            documento.faturamento = faturamento
            documento.save()
            messages.success(request, 'Documento anexado com sucesso!')
            return redirect('faturamento_medico:detalhes', pk=faturamento.pk)
    else:
        form = DocumentoAnexadoForm()

    context = {
        'form': form,
        'faturamento': faturamento,
        'titulo': f'Anexar Documento - {faturamento}'
    }

    return render(request, 'faturamento_medico/anexar_documento.html', context)


@require_GET
@xframe_options_sameorigin
def download_documento(request, pk):
    """View para fazer download/visualizar de um documento anexado."""
    documento = get_object_or_404(DocumentoAnexado, pk=pk)

    extensao = (documento.get_file_extension() or '').lstrip('.').lower()
    if not extensao and documento.arquivo:
        extensao = documento.arquivo.name.rsplit('.', 1)[-1].lower()

    content_types = {
        'pdf': 'application/pdf',
        'jpg': 'image/jpeg',
        'jpeg': 'image/jpeg',
        'png': 'image/png',
        'gif': 'image/gif',
    }
    content_type = content_types.get(extensao, 'application/octet-stream')
    filename = (documento.nome or '').strip()
    if not filename and documento.arquivo:
        filename = os.path.basename(documento.arquivo.name)
    if not filename:
        filename = f'documento-{pk}'
    if extensao and not filename.lower().endswith(f'.{extensao}'):
        filename = f'{filename}.{extensao}'

    try:
        file_obj = documento.arquivo.open('rb')
    except FileNotFoundError:
        raise Http404('Arquivo não encontrado') from None
    except OSError as exc:
        logger.warning('Erro ao abrir documento anexado #%s: %s', pk, exc)
        raise Http404('Arquivo não encontrado') from exc

    inline = (request.GET.get('inline') or '').lower() in ('1', 'true', 'yes')
    response = FileResponse(file_obj, content_type=content_type)
    response['Content-Disposition'] = content_disposition_header(
        as_attachment=not inline,
        filename=filename,
    )
    if inline:
        response['Cache-Control'] = 'private, max-age=300'
    return response


def excluir_documento(request, pk):
    """View para excluir um documento anexado"""
    documento = get_object_or_404(DocumentoAnexado, pk=pk)
    faturamento_pk = documento.faturamento.pk

    if request.method == 'POST':
        # Remove o arquivo do sistema de arquivos
        if documento.arquivo:
            documento.arquivo.delete(save=False)
        # Remove o registro do banco
        documento.delete()
        messages.success(request, 'Documento excluído com sucesso!')
        return redirect('faturamento_medico:detalhes', pk=faturamento_pk)

    context = {
        'documento': documento,
    }

    return render(request, 'faturamento_medico/confirmar_exclusao_documento.html', context)


def adicionar_item_servico(request, pk):
    """View para adicionar item de serviço a um faturamento"""
    faturamento = get_object_or_404(FaturamentoMedico, pk=pk)

    if request.method == 'POST':
        form = ItemServicoForm(request.POST, faturamento=faturamento)
        if form.is_valid():
            # Pegar os dados do POST
            cabecalho_id = request.POST.get('cabecalho')
            codigo_servico = request.POST.get('codigo_servico')
            qt = form.cleaned_data.get('qt', 1)
            valor = form.cleaned_data.get('valor', 0)

            if cabecalho_id and codigo_servico:
                from servicos_medicos.models import Cabecalho, ServicosMedicos
                try:
                    cabecalho = Cabecalho.objects.get(id=cabecalho_id)
                    servico = ServicosMedicos.objects.get(codigo=codigo_servico)

                    ItemServico.objects.create(
                        faturamento=faturamento,
                        codigo_servico=servico.codigo,
                        servico=servico.servicos,
                        porte=servico.porte_anestesico,
                        valor=valor,
                        qt=qt
                    )
                    from faturamento_medico.services.transvaginal_lancamento import (
                        separar_item_transvaginal,
                    )
                    item = faturamento.itens_servico.order_by('-id').first()
                    if item:
                        separar_item_transvaginal(item)
                        faturamento = item.faturamento
                    # Atualiza o total do faturamento
                    faturamento.atualizar_total()
                    messages.success(request, 'Item de serviço adicionado com sucesso!')
                    return redirect('faturamento_medico:detalhes', pk=faturamento.pk)
                except (Cabecalho.DoesNotExist, ServicosMedicos.DoesNotExist):
                    messages.error(request, 'Cabeçalho ou serviço não encontrado.')
            else:
                messages.error(request, 'Selecione um cabeçalho e digite um código de serviço.')
    else:
        form = ItemServicoForm(faturamento=faturamento)

    context = {
        'form': form,
        'faturamento': faturamento,
        'titulo': f'Adicionar Item de Serviço - {faturamento}'
    }

    return render(request, 'faturamento_medico/adicionar_item_servico.html', context)


def editar_item_servico(request, pk):
    """View para editar item de serviço"""
    item = get_object_or_404(ItemServico, pk=pk)

    if request.method == 'POST':
        logger.info(f"Editando item {pk}, POST data: {request.POST}")
        # Para edição, cabecalho não é necessário
        post_data = request.POST.copy()
        form = ItemServicoForm(post_data, instance=item, faturamento=item.faturamento)
        logger.info(f"Form is_valid: {form.is_valid()}")
        if form.is_valid():
            logger.info("Salvando form")
            saved_item = form.save()
            logger.info(f"Item salvo: {saved_item.id}, valor: {saved_item.valor}, qt: {saved_item.qt}, total: {saved_item.total}")
            # Atualiza o total do faturamento
            item.faturamento.atualizar_total()
            logger.info(f"Total do faturamento atualizado: {item.faturamento.total}")
            messages.success(request, 'Item de serviço atualizado com sucesso!')
            return redirect('faturamento_medico:detalhes', pk=item.faturamento.pk)
        else:
            logger.error(f"Form errors: {form.errors}")
    else:
        form = ItemServicoForm(instance=item, faturamento=item.faturamento)

    context = {
        'form': form,
        'item': item,
        'faturamento': item.faturamento,
        'titulo': f'Editar Item de Serviço - {item.faturamento}'
    }

    return render(request, 'faturamento_medico/editar_item_servico.html', context)


def excluir_item_servico(request, pk):
    """View para excluir item de serviço"""
    item = get_object_or_404(ItemServico, pk=pk)
    faturamento_pk = item.faturamento.pk

    if request.method == 'POST':
        item.delete()
        # Atualiza o total do faturamento
        item.faturamento.atualizar_total()
        messages.success(request, 'Item de serviço excluído com sucesso!')
        return redirect('faturamento_medico:detalhes', pk=faturamento_pk)

    context = {
        'item': item,
    }

    return render(request, 'faturamento_medico/confirmar_exclusao_item.html', context)


def adicionar_lancamento_anestesista(request, pk):
    """Adiciona lançamento de anestesista (exame com sedação)."""
    faturamento = get_object_or_404(FaturamentoMedico, pk=pk)

    if request.method == 'POST':
        form = LancamentoAnestesistaForm(request.POST, faturamento=faturamento)
        if form.is_valid():
            form.save()
            messages.success(request, 'Lançamento de anestesista registrado com sucesso!')
            return redirect('faturamento_medico:editar', pk=faturamento.pk)
    else:
        form = LancamentoAnestesistaForm(faturamento=faturamento)

    itens_exame = {
        str(item.pk): (item.servico or '')
        for item in faturamento.itens_servico.all()
    }

    return render(request, 'faturamento_medico/lancamento_anestesista_form.html', {
        'form': form,
        'faturamento': faturamento,
        'titulo': 'Lançar anestesista',
        'itens_exame_json': json.dumps(itens_exame, ensure_ascii=False),
    })


def editar_lancamento_anestesista(request, pk):
    """Edita lançamento de anestesista."""
    lancamento = get_object_or_404(LancamentoAnestesistaExame.objects.select_related('faturamento'), pk=pk)
    faturamento = lancamento.faturamento

    if request.method == 'POST':
        form = LancamentoAnestesistaForm(request.POST, instance=lancamento, faturamento=faturamento)
        if form.is_valid():
            form.save()
            messages.success(request, 'Lançamento de anestesista atualizado!')
            return redirect('faturamento_medico:editar', pk=faturamento.pk)
    else:
        form = LancamentoAnestesistaForm(instance=lancamento, faturamento=faturamento)

    itens_exame = {
        str(item.pk): (item.servico or '')
        for item in faturamento.itens_servico.all()
    }

    return render(request, 'faturamento_medico/lancamento_anestesista_form.html', {
        'form': form,
        'faturamento': faturamento,
        'titulo': 'Editar lançamento anestesista',
        'itens_exame_json': json.dumps(itens_exame, ensure_ascii=False),
    })


def excluir_lancamento_anestesista(request, pk):
    """Exclui lançamento de anestesista."""
    lancamento = get_object_or_404(LancamentoAnestesistaExame, pk=pk)
    faturamento_pk = lancamento.faturamento_id

    if request.method == 'POST':
        lancamento.delete()
        messages.success(request, 'Lançamento de anestesista excluído!')
        return redirect('faturamento_medico:editar', pk=faturamento_pk)

    return render(request, 'faturamento_medico/confirmar_exclusao_lancamento_anestesista.html', {
        'lancamento': lancamento,
    })


@require_POST
def marcar_lancamento_anestesista_pago(request, pk):
    """Marca ou desmarca repasse de sedação como pago (relatório anestesista)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    lancamento = get_object_or_404(
        LancamentoAnestesistaExame.objects.select_related('faturamento'),
        pk=pk,
    )
    if lancamento.faturamento.empresa_id != int(empresa_id):
        messages.error(request, 'Sem permissão para alterar este lançamento.')
        return redirect('faturamento_medico:ftlistar')

    acao = (request.POST.get('acao') or 'marcar').strip().lower()
    lancamento.pago = acao != 'desmarcar'
    lancamento.save(update_fields=['pago'])

    if lancamento.pago:
        messages.success(request, f'Lançamento marcado como pago: {lancamento.exame}.')
    else:
        messages.info(request, f'Marcação de pago removida: {lancamento.exame}.')

    next_url = (request.POST.get('next') or '').strip()
    if next_url.startswith('/'):
        return redirect(next_url)
    return redirect('faturamento_medico:relatorio_sedacao_anestesista')


@login_required
def conferencia_faturamento(request):
    """Pendências de status de conferência e agendamento Confirmado (RIS / PACS)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('dashboard:relatorio_mensal')

    from datetime import date

    from empresa.models import Empresa
    from faturamento_medico.services.conferencia_pendencias import montar_conferencia_pendencias

    hoje = date.today()
    ano, mes = hoje.year, hoje.month
    mes_param = (request.GET.get('mes') or '').strip()
    if mes_param:
        try:
            partes = mes_param.split('-')
            if len(partes) == 2:
                ano = int(partes[0])
                mes = int(partes[1])
                if mes < 1 or mes > 12:
                    raise ValueError('mês inválido')
        except (TypeError, ValueError):
            messages.warning(request, 'Mês inválido; usando o mês atual.')

    empresa = Empresa.objects.filter(pk=empresa_id).first()
    ctx = montar_conferencia_pendencias(empresa_id, ano, mes)
    ctx['empresa'] = empresa
    ctx['mes_filtro_input'] = ctx['mes_filtro']
    return render(request, 'faturamento_medico/conferencia.html', ctx)


def _tratar_falha_acerto_caixa(request, exc, *, empresa_id, logger):
    from django.db import InterfaceError
    from django.db.utils import Error as DjangoDbError
    from django.db.utils import OperationalError, ProgrammingError

    try:
        from SaudeFinanceira.db_schema import capturar_erro_schema, mensagem_schema_desatualizado
    except ImportError:
        capturar_erro_schema = None
        mensagem_schema_desatualizado = None

    logger.exception('acerto_caixa empresa=%s', empresa_id)
    msg = None
    if capturar_erro_schema:
        msg = capturar_erro_schema(exc, contexto='acerto de caixa')
    if not msg and isinstance(exc, InterfaceError):
        msg = (
            'A conexão com o banco expirou ao abrir o acerto de caixa. '
            'Use um período menor (até cerca de 1 mês) e tente novamente.'
        )
    if not msg and isinstance(exc, (ProgrammingError, OperationalError, DjangoDbError)):
        if mensagem_schema_desatualizado:
            msg = mensagem_schema_desatualizado('acerto de caixa')
        else:
            msg = (
                'O banco no servidor está desatualizado. '
                'Execute python manage.py migrate --noinput no Shell do Render.'
            )
    if not msg:
        msg = (
            'Não foi possível abrir o acerto de caixa. '
            'Confira os logs do servidor ou execute python manage.py migrate no Render.'
        )
    messages.error(request, msg)
    try:
        return redirect('faturamento_medico:ftlistar')
    except Exception:
        from django.http import HttpResponse

        return HttpResponse(msg, status=503, content_type='text/plain; charset=utf-8')


@login_required
def acerto_caixa(request):
    """Fechamento / acerto de caixa — procedimentos, NF e resumos de pagamento/aguardando faturamento."""
    import logging

    logger = logging.getLogger(__name__)
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('dashboard:relatorio_mensal')

    try:
        from django.db import close_old_connections
        from django.db.utils import OperationalError, ProgrammingError

        from empresa.models import Empresa
        from faturamento_medico.services.acerto_caixa import montar_contexto_acerto_caixa

        close_old_connections()
        empresa = Empresa.objects.filter(pk=empresa_id).first()
        contexto = montar_contexto_acerto_caixa(request, empresa_id)
        close_old_connections()
        contexto.setdefault('grade_oculta_resumo_ano', False)
        contexto.setdefault('resumo_pode_abrir_direto', False)
        contexto.setdefault('periodo_resumo_fmt', contexto.get('periodo_fmt', ''))
        contexto.setdefault('dias_resumo', [])
        contexto.setdefault('modo_resumo_ano_leve', False)
        contexto.setdefault('acerto_botao_ano_habilitado', False)
        contexto.setdefault('caixas_acerto_grade', contexto.get('caixas_acerto'))
        contexto.setdefault('caixa_filtro_unico', '')
        contexto['empresa'] = empresa
        contexto['redirect_qs'] = request.GET.urlencode()
        return render(request, 'faturamento_medico/acerto_caixa.html', contexto)
    except (ProgrammingError, OperationalError) as exc:
        return _tratar_falha_acerto_caixa(request, exc, empresa_id=empresa_id, logger=logger)
    except MemoryError as exc:
        messages.error(
            request,
            'Período ou volume de exames grande demais para o acerto de caixa. '
            'Reduza o intervalo de datas ou filtre por caixa/paciente.',
        )
        return redirect(f"{reverse('faturamento_medico:acerto_caixa')}?{request.GET.urlencode()}")
    except Exception as exc:
        return _tratar_falha_acerto_caixa(request, exc, empresa_id=empresa_id, logger=logger)


@login_required
def acerto_caixa_detalhe_solicitante(request):
    """AJAX: drill-down do médico solicitante (modalidade, viabilidade, pagamento)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'error': 'Empresa não selecionada.'}, status=400)
    nome = (request.GET.get('solicitante') or '').strip()
    if not nome:
        return JsonResponse({'error': 'Informe o solicitante.'}, status=400)
    try:
        from faturamento_medico.services.acerto_caixa import (
            montar_detalhe_solicitante_acerto_por_nome,
            montar_linhas_grade_acerto_caixa,
        )

        base = montar_linhas_grade_acerto_caixa(request, empresa_id)
        bloco = montar_detalhe_solicitante_acerto_por_nome(
            base['linhas_grade'],
            nome,
        )
        if not bloco:
            return JsonResponse(
                {'error': 'Sem detalhes para este solicitante no período filtrado.'},
                status=404,
            )
        return JsonResponse(bloco)
    except Exception as exc:
        import logging

        logging.getLogger(__name__).exception(
            'acerto_caixa_detalhe_solicitante empresa=%s solicitante=%r',
            empresa_id,
            nome,
        )
        return JsonResponse(
            {'error': 'Não foi possível carregar os detalhes. Tente novamente.'},
            status=500,
        )


@login_required
@require_POST
def salvar_acerto_caixa_faturamento(request):
    """AJAX: marca paciente para acerto de caixa e define o caixa."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'error': 'Empresa não selecionada.'}, status=400)
    try:
        faturamento_id = int(request.POST.get('faturamento_id') or 0)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Faturamento inválido.'}, status=400)
    if not faturamento_id:
        return JsonResponse({'error': 'Informe o faturamento.'}, status=400)

    from faturamento_medico.models import CAIXAS_ACERTO_VALORES, FaturamentoMedico, rotulo_caixa_acerto
    from faturamento_medico.services.contas_caixa_acerto import conta_caixa_valida

    from faturamento_medico.services.acerto_caixa import faturamento_caixa_bloqueado

    faturamento = get_object_or_404(FaturamentoMedico, pk=faturamento_id, empresa_id=empresa_id)
    if faturamento_caixa_bloqueado(faturamento):
        return JsonResponse(
            {'error': 'Caixa fechado neste período. Reabra o caixa para alterar.'},
            status=403,
        )
    marcado = request.POST.get('marcado_acerto_caixa') in ('1', 'true', 'on', 'yes')
    caixa = (request.POST.get('caixa_acerto') or '').strip()
    if caixa and caixa not in CAIXAS_ACERTO_VALORES and not conta_caixa_valida(empresa_id, caixa):
        return JsonResponse({'error': 'Caixa inválido.'}, status=400)

    if marcado and not caixa:
        return JsonResponse({'error': 'Selecione o caixa ao marcar para acerto.'}, status=400)
    faturamento.marcado_acerto_caixa = marcado
    faturamento.caixa_acerto = caixa if marcado else ''

    faturamento.save(update_fields=['marcado_acerto_caixa', 'caixa_acerto'])
    caixa_exib = rotulo_caixa_acerto(faturamento.caixa_acerto, empresa_id) if faturamento.caixa_acerto else (
        (faturamento.checkin_por or '-').strip() or '-'
    )
    return JsonResponse({
        'ok': True,
        'marcado_acerto_caixa': faturamento.marcado_acerto_caixa,
        'caixa_acerto': faturamento.caixa_acerto,
        'caixa_exibicao': caixa_exib,
    })


@login_required
@require_POST
def salvar_pagamentos_acerto_caixa(request):
    """AJAX: rateio manual de formas de pagamento no acerto de caixa."""
    import json
    from decimal import Decimal

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'error': 'Empresa não selecionada.'}, status=400)
    try:
        faturamento_id = int(request.POST.get('faturamento_id') or 0)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Faturamento inválido.'}, status=400)
    if not faturamento_id:
        return JsonResponse({'error': 'Informe o faturamento.'}, status=400)

    from faturamento_medico.models import FaturamentoMedico
    from faturamento_medico.services.acerto_caixa import faturamento_caixa_bloqueado
    from faturamento_medico.services.pagamentos_acerto_caixa import (
        pagamentos_manuais_faturamento,
        serializar_pagamentos_json,
        texto_forma_pgto,
        validar_e_normalizar_pagamentos,
    )
    from faturamento_medico.services.vincular_nota_solicitante import (
        valor_nf_rateio_acerto_caixa,
    )

    faturamento = get_object_or_404(FaturamentoMedico, pk=faturamento_id, empresa_id=empresa_id)
    if faturamento_caixa_bloqueado(faturamento):
        return JsonResponse(
            {'error': 'Caixa fechado neste período. Reabra o caixa para alterar.'},
            status=403,
        )
    try:
        linhas = json.loads(request.POST.get('pagamentos') or '[]')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'JSON de pagamentos inválido.'}, status=400)

    valor_esperado, notas_vinculadas = valor_nf_rateio_acerto_caixa(empresa_id, faturamento)
    rotulo_valor = 'valor da NF'
    if notas_vinculadas:
        numeros = [str(n.get('numero') or '').strip() for n in notas_vinculadas]
        numeros = [n for n in numeros if n]
        if len(numeros) == 1:
            rotulo_valor = f'valor da NF {numeros[0]}'
        elif len(numeros) > 1:
            rotulo_valor = f'valor das NFs ({", ".join(numeros)})'
    if valor_esperado is None:
        valor_esperado = faturamento.total or Decimal('0')
        rotulo_valor = 'valor do atendimento (sem NF vinculada na grade)'

    normalizado, erro = validar_e_normalizar_pagamentos(
        linhas,
        valor_esperado=valor_esperado,
        rotulo_valor_esperado=rotulo_valor,
    )
    if erro:
        return JsonResponse({'error': erro}, status=400)
    assert normalizado is not None

    faturamento.pagamentos_acerto_json = [
        {'cobranca_id': row['cobranca_id'], 'valor': str(row['valor'])}
        for row in normalizado
    ]
    faturamento.save(update_fields=['pagamentos_acerto_json'])
    pagamentos = pagamentos_manuais_faturamento(faturamento)
    forma_texto = texto_forma_pgto(pagamentos)
    return JsonResponse({
        'ok': True,
        'forma_pgto': forma_texto,
        'pagamentos_acerto_json': serializar_pagamentos_json(pagamentos),
    })


@login_required
def imprimir_acerto_caixa(request):
    """Versão para impressão do Acerto de Caixa (mesmos filtros da tela)."""
    import logging

    logger = logging.getLogger(__name__)
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('dashboard:relatorio_mensal')

    try:
        from empresa.models import Empresa
        from faturamento_medico.services.acerto_caixa import montar_contexto_acerto_caixa

        empresa = Empresa.objects.filter(pk=empresa_id).first()
        contexto = montar_contexto_acerto_caixa(request, empresa_id)
        contexto['empresa'] = empresa
        qs_voltar = request.GET.copy()
        qs_voltar.pop('modo', None)
        contexto['redirect_qs'] = qs_voltar.urlencode()
        contexto['modo_resumo'] = request.GET.get('modo') == 'resumo'
        contexto['auto_print'] = request.GET.get('auto_print') == '1'
        return render(request, 'faturamento_medico/imprimir_acerto_caixa.html', contexto)
    except Exception as exc:
        return _tratar_falha_acerto_caixa(request, exc, empresa_id=empresa_id, logger=logger)


@login_required
def exportar_resumo_acerto_caixa_excel(request):
    """Excel do resumo mensal (por dia) ou anual (por mês), mesmo layout das matrizes da tela."""
    import logging
    from io import BytesIO

    from django.http import HttpResponse

    from faturamento_medico.services.acerto_caixa import montar_contexto_acerto_caixa
    from faturamento_medico.services.exportar_resumo_acerto_excel import (
        montar_workbook_resumo_acerto,
    )

    logger = logging.getLogger(__name__)
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('dashboard:relatorio_mensal')

    try:
        ctx = montar_contexto_acerto_caixa(request, empresa_id)
        visao = (request.GET.get('visao_resumo') or 'mes').strip().lower()
        if visao not in ('mes', 'ano'):
            visao = 'mes'
        wb = montar_workbook_resumo_acerto(ctx, visao=visao)
        buf = BytesIO()
        wb.save(buf)
        buf.seek(0)
        di = request.GET.get('data_inicio') or ctx.get('filtros', {}).get('data_inicio', '')
        df = request.GET.get('data_fim') or ctx.get('filtros', {}).get('data_fim', '')
        sufixo = 'anual' if visao == 'ano' else 'mensal'
        nome = f'acerto_caixa_resumo_{sufixo}_{di}_{df}.xlsx'
        resp = HttpResponse(
            buf.getvalue(),
            content_type=(
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            ),
        )
        resp['Content-Disposition'] = content_disposition_header(
            as_attachment=True,
            filename=nome,
        )
        return resp
    except Exception as exc:
        logger.exception('exportar_resumo_acerto_caixa_excel empresa=%s', empresa_id)
        messages.error(request, 'Não foi possível gerar o Excel do resumo.')
        qs = request.GET.urlencode()
        url = reverse('faturamento_medico:acerto_caixa')
        return redirect(f'{url}?{qs}' if qs else url)


@login_required
@require_POST
def fechar_acerto_caixa(request):
    """Fecha o acerto para os caixas selecionados no filtro (grava data e saldo)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('dashboard:relatorio_mensal')

    from faturamento_medico.services.acerto_caixa import fechar_acertos_caixa

    criados, erros = fechar_acertos_caixa(request, empresa_id, usuario=request.user)
    for msg in erros:
        messages.warning(request, msg)
    if criados:
        from faturamento_medico.models import rotulo_caixa_acerto as rotulo_caixa

        rotulos = ', '.join(rotulo_caixa(f.caixa, empresa_id) for f in criados)
        messages.success(
            request,
            f'Caixa fechado: {rotulos}. Saldo registrado em {len(criados)} fechamento(s).',
        )
    elif not erros:
        messages.info(request, 'Nenhum caixa foi fechado.')

    qs = request.GET.urlencode()
    url = reverse('faturamento_medico:acerto_caixa')
    if qs:
        url = f'{url}?{qs}'
    return redirect(url)


@login_required
@require_POST
def reabrir_acerto_caixa(request):
    """Reabre um fechamento de acerto de caixa."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('dashboard:relatorio_mensal')

    from faturamento_medico.models import AcertoCaixaFechamento, rotulo_caixa_acerto
    from faturamento_medico.services.acerto_caixa import reabrir_acerto_caixa as reabrir_svc

    try:
        fechamento_id = int(request.POST.get('fechamento_id') or 0)
    except (TypeError, ValueError):
        fechamento_id = 0
    fechamento = get_object_or_404(
        AcertoCaixaFechamento,
        pk=fechamento_id,
        empresa_id=empresa_id,
    )
    try:
        reabrir_svc(fechamento, usuario=request.user)
    except ValueError as exc:
        messages.error(request, str(exc))
    else:
        messages.success(
            request,
            f'{rotulo_caixa_acerto(fechamento.caixa, empresa_id)} reaberto. '
            f'Você pode alterar o caixa novamente.',
        )

    qs = request.GET.urlencode()
    url = reverse('faturamento_medico:acerto_caixa')
    if qs:
        url = f'{url}?{qs}'
    return redirect(url)


def relatorio_sedacao_anestesista(request):
    """Relatório de sedação anestesista por período (data do faturamento)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    data_inicio = _parse_data_filtro(request.GET.get('data_inicio'))
    data_fim = _parse_data_filtro(request.GET.get('data_fim'))
    if not data_inicio or not data_fim:
        data_inicio, data_fim = _periodo_filtro_padrao()
    if data_inicio > data_fim:
        data_inicio, data_fim = data_fim, data_inicio

    anestesista = (request.GET.get('anestesista') or '').strip()

    from .relatorio_sedacao_anestesista import montar_relatorio_sedacao_anestesista

    dados = montar_relatorio_sedacao_anestesista(
        empresa_id,
        data_inicio,
        data_fim,
        anestesista=anestesista,
    )

    if request.GET.get('formato') == 'excel':
        wb = Workbook()
        ws = wb.active
        ws.title = 'Sedacao Anestesista'
        headers = [
            'Data', 'Paciente', 'Procedimento', 'Exame', 'Médico anestesista', 'Valor sedação', 'Médico', 'Pago',
        ]
        for col, titulo in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col, value=titulo)
            cell.font = Font(bold=True)
        for row_idx, linha in enumerate(dados['linhas'], 2):
            ws.cell(row=row_idx, column=1, value=linha['data_fmt'])
            ws.cell(row=row_idx, column=2, value=linha['paciente'])
            ws.cell(row=row_idx, column=3, value=linha['procedimento'])
            ws.cell(row=row_idx, column=4, value=linha['exame'])
            ws.cell(row=row_idx, column=5, value=linha['medico_anestesista'])
            ws.cell(row=row_idx, column=6, value=float(linha['valor_sedacao']))
            ws.cell(row=row_idx, column=7, value=linha['medico'])
            ws.cell(row=row_idx, column=8, value='Sim' if linha.get('pago') else 'Não')
        tot_row = len(dados['linhas']) + 2
        ws.cell(row=tot_row, column=5, value='TOTAL').font = Font(bold=True)
        ws.cell(row=tot_row, column=6, value=float(dados['total_valor'])).font = Font(bold=True)

        from io import BytesIO
        from django.http import HttpResponse
        buffer = BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        nome_arquivo = f'relatorio_sedacao_{data_inicio:%Y%m%d}_{data_fim:%Y%m%d}.xlsx'
        response = HttpResponse(
            buffer.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = f'attachment; filename="{nome_arquivo}"'
        return response

    try:
        empresa = Empresa.objects.get(id=empresa_id)
    except Empresa.DoesNotExist:
        empresa = None

    params_voltar = _query_relatorio_sedacao({
        'data_inicio': data_inicio.isoformat(),
        'data_fim': data_fim.isoformat(),
        'anestesista': anestesista,
    })

    context = {
        'empresa': empresa,
        'linhas': [
            {**l, 'valor_fmt': _moeda_br(l['valor_sedacao'])}
            for l in dados['linhas']
        ],
        'total_valor_fmt': _moeda_br(dados['total_valor']),
        'quantidade': dados['quantidade'],
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'anestesista': anestesista,
        'excel_url': f"{reverse('faturamento_medico:relatorio_sedacao_anestesista')}?{params_voltar}&formato=excel",
        'relatorio_url': request.get_full_path,
    }
    return render(request, 'faturamento_medico/relatorio_sedacao_anestesista.html', context)


def fechamento_repasse(request):
    """View para fechamento de repasse para anestesista"""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:listar')

    # Filtros para seleção
    data_inicio = request.GET.get('data_inicio')
    data_fim = request.GET.get('data_fim')
    convenios = request.GET.getlist('convenio')
    data_fechamento = request.GET.get('data_fechamento')
    anestesista = request.GET.get('anestesista')
    codigo_relatorio = request.GET.get('codigo_relatorio', '')
    mostrar_fechados = request.GET.get('mostrar_fechados', 'false').lower() == 'true'

    # Buscar convênios disponíveis para a empresa
    convenios_disponiveis = []
    if empresa_id:
        from servicos_medicos.models import Convenio
        convenios_disponiveis = list(Convenio.objects.filter(empresa_id=empresa_id).order_by('nome'))
        if not convenios_disponiveis:
            # Convênios padrão se nenhum for encontrado para a empresa
            convenios_padrao = [
                {'nome': 'CBSAUDE'},
                {'nome': 'PM'},
                {'nome': 'UNIMED'},
                {'nome': 'BRADESCO'},
                {'nome': 'GEAP'},
                {'nome': 'SAUDE CAIXA'},
                {'nome': 'POSTAL SAUDE'},
                {'nome': 'FUSEX'},
                {'nome': 'LIFE EMPRESARIAL'},
                {'nome': 'CASSI'},
                {'nome': 'GCARD'},
                {'nome': 'PERSONAL NET'},
            ]
            convenios_disponiveis = convenios_padrao

    # Query base
    faturamentos = FaturamentoMedico.objects.filter(empresa_id=empresa_id)

    # Aplicar filtros
    if data_inicio:
        faturamentos = faturamentos.filter(data_fechamento__gte=data_inicio)
    if data_fim:
        faturamentos = faturamentos.filter(data_fechamento__lte=data_fim)
    if convenios:
        q_objects = Q()
        for conv in convenios:
            if conv:
                q_objects |= _q_convenio_filtro(conv)
        faturamentos = faturamentos.filter(q_objects)
    if anestesista:
        faturamentos = faturamentos.filter(anestesista__icontains=anestesista)
    faturamentos = _aplicar_filtro_codigo_relatorio(faturamentos, codigo_relatorio)

    # Filtrar apenas faturamentos com anestesista
    faturamentos = faturamentos.exclude(anestesista__isnull=True).exclude(anestesista='')

    # Processar fechamento se for POST
    if request.method == 'POST':
        faturamentos_ids = request.POST.getlist('faturamentos_selecionados')

        if request.POST.get('aplicar_comissao'):
            from decimal import Decimal

            def _resp_comissao(ok: bool, msg: str, *, status: int = 200):
                if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                    return JsonResponse({'success': ok, 'message': msg}, status=status)
                if ok:
                    messages.success(request, msg)
                else:
                    messages.error(request, msg)
                return redirect('faturamento_medico:fechamento_repasse')

            if not faturamentos_ids:
                return _resp_comissao(False, 'Selecione pelo menos um faturamento.', status=400)

            try:
                percentual_imposto = Decimal(
                    str(request.POST.get('percentual_imposto', '0')).replace(',', '.')
                )
                percentual_comissao = Decimal(
                    str(request.POST.get('percentual_comissao', '0')).replace(',', '.')
                )
            except (InvalidOperation, ValueError):
                return _resp_comissao(False, 'Percentuais inválidos.', status=400)

            try:
                faturamentos_ids = [int(id.strip()) for id in faturamentos_ids if id.strip()]
            except (ValueError, TypeError) as e:
                logger.error(f"Erro ao converter IDs: {e}. faturamentos_ids: {faturamentos_ids}")
                return _resp_comissao(False, 'IDs de faturamentos inválidos.', status=400)

            faturamentos_sel = FaturamentoMedico.objects.filter(
                id__in=faturamentos_ids,
                empresa_id=empresa_id,
            )
            if not faturamentos_sel.exists():
                return _resp_comissao(False, 'Nenhum faturamento encontrado para os IDs selecionados.', status=404)

            for faturamento in faturamentos_sel:
                total_decimal = Decimal(str(faturamento.total or 0))
                valor_imposto = (total_decimal * percentual_imposto / 100).quantize(Decimal('0.01'))
                base_comissao = total_decimal - valor_imposto
                valor_comissao = (base_comissao * percentual_comissao / 100).quantize(Decimal('0.01'))

                faturamento.percentual_imposto = percentual_imposto
                faturamento.percentual_comissao = percentual_comissao
                faturamento.valor_imposto = valor_imposto
                faturamento.valor_comissao = valor_comissao
                faturamento.save()

            return _resp_comissao(
                True,
                f'Comissão aplicada com sucesso para {faturamentos_sel.count()} faturamento(s)!',
            )

        elif faturamentos_ids:
            # Usar data atual se não foi fornecida
            if not data_fechamento:
                data_fechamento = timezone.now().date()

            # Gerar código único para este fechamento com bloqueio de transação
            from django.db import transaction
            max_attempts = 10
            attempt = 0
            codigo_fechamento = None

            while attempt < max_attempts:
                codigo_fechamento = str(uuid.uuid4())[:8].upper()
                logger.info(f"Código de fechamento gerado (tentativa {attempt + 1}): {codigo_fechamento}")

                # Verificar se o código já existe
                with transaction.atomic():
                    existing_with_code = FaturamentoMedico.objects.select_for_update().filter(codigo_fechamento=codigo_fechamento)
                    if not existing_with_code.exists():
                        logger.info(f"Código de fechamento único encontrado: {codigo_fechamento}")
                        break
                    else:
                        logger.warning(f"Código de fechamento {codigo_fechamento} já existe em {existing_with_code.count()} registros")
                        attempt += 1

            if attempt >= max_attempts:
                logger.error("Não foi possível gerar um código único após várias tentativas")
                messages.error(request, 'Erro interno: não foi possível gerar código único de fechamento.')
                return redirect('faturamento_medico:fechamento_repasse')

            # Buscar faturamentos selecionados para verificar status
            faturamentos_selecionados = FaturamentoMedico.objects.filter(
                id__in=faturamentos_ids,
                empresa_id=empresa_id
            )
            logger.info(f"Faturamentos selecionados: {len(faturamentos_selecionados)}")

            # Verificar se algum já está fechado
            faturamentos_ja_fechados = faturamentos_selecionados.filter(data_fechamento__isnull=False)
            if faturamentos_ja_fechados.exists():
                logger.warning(f"Encontrados {faturamentos_ja_fechados.count()} faturamentos já fechados:")
                for fat in faturamentos_ja_fechados:
                    logger.warning(f"  ID {fat.id}: data_fechamento={fat.data_fechamento}, codigo_fechamento={fat.codigo_fechamento}")

            # Verificar códigos de fechamento existentes nos faturamentos selecionados
            faturamentos_com_codigo = faturamentos_selecionados.filter(codigo_fechamento__isnull=False)
            if faturamentos_com_codigo.exists():
                logger.info(f"Faturamentos selecionados que já têm código de fechamento:")
                for fat in faturamentos_com_codigo:
                    logger.info(f"  ID {fat.id}: codigo_fechamento={fat.codigo_fechamento}")

            # Atualizar data de fechamento, status e código para os faturamentos selecionados
            # Primeiro, verificar se algum faturamento já tem um código de fechamento
            faturamentos_com_codigo_existente = FaturamentoMedico.objects.filter(
                id__in=faturamentos_ids,
                empresa_id=empresa_id,
                codigo_fechamento__isnull=False
            )

            if faturamentos_com_codigo_existente.exists():
                logger.warning(f"Encontrados {faturamentos_com_codigo_existente.count()} faturamentos que já têm código de fechamento:")
                for fat in faturamentos_com_codigo_existente:
                    logger.warning(f"  ID {fat.id}: codigo_fechamento={fat.codigo_fechamento}")
                # Para estes, não sobrescrever o código existente
                faturamentos_ids_para_atualizar = [id for id in faturamentos_ids if id not in [fat.id for fat in faturamentos_com_codigo_existente]]
                logger.info(f"Atualizando apenas {len(faturamentos_ids_para_atualizar)} faturamentos sem código existente")
            else:
                faturamentos_ids_para_atualizar = faturamentos_ids

            if faturamentos_ids_para_atualizar:
                # SOLUÇÃO DEFINITIVA: Usar códigos únicos por faturamento
                updated_count = 0
                for faturamento_id in faturamentos_ids_para_atualizar:
                    # Gerar código único para cada faturamento
                    faturamento_codigo = str(uuid.uuid4())[:8].upper()

                    try:
                        # Tentar atualizar este faturamento específico com código único
                        count = FaturamentoMedico.objects.filter(
                            id=faturamento_id,
                            empresa_id=empresa_id,
                            codigo_fechamento__isnull=True,  # Só atualizar se não tiver código
                            status__in=['pendente', 'enviado', 'aguardando_pagamento']
                        ).update(
                            data_fechamento=data_fechamento,
                            status='finalizado',
                            codigo_fechamento=faturamento_codigo
                        )
                        if count > 0:
                            updated_count += count
                            logger.info(f"Faturamento {faturamento_id} atualizado com código único {faturamento_codigo}")
                        else:
                            logger.warning(f"Faturamento {faturamento_id} não foi atualizado (já processado ou não encontrado)")
                    except Exception as e:
                        logger.error(f"Erro ao atualizar faturamento {faturamento_id}: {e}")
                        # Mesmo com códigos únicos, pode haver race condition, mas é muito improvável
                        raise e

                logger.info(f"Total de faturamentos atualizados com códigos únicos: {updated_count}")
                if updated_count > 0:
                    messages.success(request, f'Fechamento realizado com sucesso! {updated_count} faturamento(s) finalizado(s) com códigos únicos.')
                else:
                    messages.warning(request, 'Nenhum faturamento foi atualizado. Todos podem já ter sido processados.')
            else:
                logger.info("Nenhum faturamento para atualizar (todos já têm código de fechamento)")
                messages.info(request, 'Todos os faturamentos selecionados já possuem código de fechamento.')

            messages.success(request, f'Fechamento realizado com sucesso para {len(faturamentos_ids)} faturamento(s)! Código: {codigo_fechamento}')
            return redirect('faturamento_medico:fechamento_repasse')

    # Filtrar baseado na opção selecionada
    if mostrar_fechados:
        # Mostrar apenas faturamentos já fechados
        faturamentos_filtrados = faturamentos.filter(data_fechamento__isnull=False)
    else:
        # Mostrar apenas faturamentos não fechados (padrão)
        faturamentos_filtrados = faturamentos.filter(data_fechamento__isnull=True)

    # Estatísticas
    total_faturamentos = faturamentos_filtrados.count()
    valor_total = sum(f.total for f in faturamentos_filtrados if f.total)

    context = {
        'faturamentos': faturamentos_filtrados,
        'total_faturamentos': total_faturamentos,
        'valor_total': valor_total,
        'convenios_disponiveis': convenios_disponiveis,
        'filtros': {
            'data_inicio': data_inicio,
            'data_fim': data_fim,
            'convenio': convenios,
            'data_fechamento': data_fechamento,
            'anestesista': anestesista,
            'codigo_relatorio': codigo_relatorio,
        },
        'mostrar_fechados': mostrar_fechados,
    }

    return render(request, 'faturamento_medico/fechamento_repasse.html', context)


def reabrir_fechamento(request, pk):
    """View para reabrir um fechamento de repasse"""
    faturamento = get_object_or_404(FaturamentoMedico, pk=pk)

    if request.method == 'POST':
        # Limpar campos de fechamento
        faturamento.data_fechamento = None
        faturamento.status = 'pendente'
        faturamento.codigo_fechamento = None
        # Manter os valores de comissão e imposto calculados
        faturamento.save()

        messages.success(request, f'Fechamento reaberto com sucesso para {faturamento.nome}!')
        return redirect('faturamento_medico:fechamento_repasse')

    context = {
        'faturamento': faturamento,
    }

    return render(request, 'faturamento_medico/confirmar_reabertura.html', context)


def exportar_excel_fechados(request):
    """Exporta os repasses fechados para Excel com cabeçalho da empresa e ordenação por convênio"""
    empresa_id = request.session.get('empresa_id')
    if empresa_id:
        faturamentos = FaturamentoMedico.objects.filter(empresa_id=empresa_id)
    else:
        faturamentos = FaturamentoMedico.objects.none()

    # Aplicar os mesmos filtros da view de fechamento_repasse
    data_inicio = request.GET.get('data_inicio')
    data_fim = request.GET.get('data_fim')
    convenios = request.GET.getlist('convenio')
    data_fechamento = request.GET.get('data_fechamento')
    anestesista = request.GET.get('anestesista')
    codigo_relatorio = request.GET.get('codigo_relatorio', '')

    # Buscar convênios disponíveis para a empresa (para compatibilidade)
    convenios_disponiveis = []
    if empresa_id:
        from servicos_medicos.models import Convenio
        convenios_disponiveis = Convenio.objects.filter(empresa_id=empresa_id).order_by('nome')

    if data_inicio:
        faturamentos = faturamentos.filter(data__gte=data_inicio)
    if data_fim:
        faturamentos = faturamentos.filter(data__lte=data_fim)
    if convenios:
        q_objects = Q()
        for conv in convenios:
            if conv:
                q_objects |= _q_convenio_filtro(conv)
        faturamentos = faturamentos.filter(q_objects)
    if anestesista:
        faturamentos = faturamentos.filter(anestesista__icontains=anestesista)
    faturamentos = _aplicar_filtro_codigo_relatorio(faturamentos, codigo_relatorio)

    # Filtrar apenas faturamentos com anestesista e fechados
    faturamentos = faturamentos.exclude(anestesista__isnull=True).exclude(anestesista='')
    faturamentos = faturamentos.filter(data_fechamento__isnull=False)

    # Ordenar por convênio
    faturamentos = faturamentos.order_by('convenio', 'data')

    # Criar workbook Excel
    wb = Workbook()
    ws = wb.active
    ws.title = "Repasses Fechados"

    # Estilo do cabeçalho
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill(start_color="4F81BD", end_color="4F81BD", fill_type="solid")

    # Estilo para cabeçalho da empresa
    empresa_font = Font(bold=True, size=14)
    empresa_fill = PatternFill(start_color="E6E6FA", end_color="E6E6FA", fill_type="solid")

    # Informações básicas da empresa
    if empresa_id:
        try:
            empresa = Empresa.objects.get(id=empresa_id)
            empresa_info = f"{empresa.razao} - CNPJ: {empresa.cnpj}"
        except Empresa.DoesNotExist:
            empresa_info = f"Empresa ID: {empresa_id} - Dados não encontrados"
    else:
        empresa_info = "Empresa não identificada"

    # Adicionar cabeçalho da empresa
    ws.cell(row=1, column=1).value = empresa_info
    ws.cell(row=1, column=1).font = empresa_font
    ws.cell(row=1, column=1).fill = empresa_fill

    # Título do relatório
    ws.cell(row=3, column=1).value = "RELATÓRIO DE REPASSES FECHADOS"
    ws.cell(row=3, column=1).font = Font(bold=True, size=16)

    # Data de geração
    from datetime import datetime
    ws.cell(row=4, column=1).value = f"Gerado em: {datetime.now().strftime('%d/%m/%Y %H:%M:%S')}"
    ws.cell(row=4, column=1).font = Font(italic=True)

    # Filtros aplicados
    filtros_texto = "Filtros aplicados:"
    if data_inicio:
        filtros_texto += f" Data início: {data_inicio}"
    if data_fim:
        filtros_texto += f" Data fim: {data_fim}"
    if data_fechamento:
        filtros_texto += f" Data fechamento: {data_fechamento}"
    if convenios:
        filtros_texto += f" Convênios: {', '.join(convenios)}"
    if anestesista:
        filtros_texto += f" Anestesista: {anestesista}"
    codigos_rel = _parse_codigos_relatorio_filtro(codigo_relatorio)
    if codigos_rel:
        filtros_texto += f" Código(s) relatório: {', '.join(codigos_rel)}"

    ws.cell(row=5, column=1).value = filtros_texto
    ws.cell(row=5, column=1).font = Font(italic=True)

    # Cabeçalhos dos dados (linha 7)
    headers = [
        'Data', 'Nome', 'Guia', 'Anestesista', 'Convênio','Codigo Relatorio' ,'Código Serviço', 'Serviço', 'QT', 'Valor Unitário',
        'Valor Total Item','Valor Total', 'Valor do Imposto', 'Valor da Comissão', 'Valor Líquido',
        'Data de Fechamento', 'Status'
    ]

    for col_num, header in enumerate(headers, 1):
        cell = ws.cell(row=7, column=col_num)
        cell.value = header
        cell.font = header_font
        cell.fill = header_fill
    # Dados (a partir da linha 8)
    current_row = 8
    for faturamento in faturamentos:
        # Buscar itens de serviço para este faturamento
        valor_liquido = float(faturamento.total or 0) - float(faturamento.valor_imposto or 0) - float(faturamento.valor_comissao or 0)
        ws.cell(row=current_row, column=1).value = faturamento.data.strftime('%d/%m/%Y') if faturamento.data else ''
        ws.cell(row=current_row, column=2).value = faturamento.nome or ''
        ws.cell(row=current_row, column=3).value = faturamento.guia or ''
        ws.cell(row=current_row, column=4).value = faturamento.anestesista or ''
        ws.cell(row=current_row, column=5).value = faturamento.convenio or ''
        ws.cell(row=current_row, column=6).value = faturamento.codigo_relatorio or ''
        itens_servico = faturamento.itens_servico.filter(faturamento_id = faturamento.id)

        if itens_servico.exists():
            # Para cada item de serviço, criar uma linha
            cont = 0;
            for item in itens_servico:
                # Calcular valor líquido
                

                
                ws.cell(row=current_row, column=7).value = item.codigo_servico or ''
                ws.cell(row=current_row, column=8).value = item.servico or ''
                ws.cell(row=current_row, column=9).value = item.qt or 0
                ws.cell(row=current_row, column=10).value = float(item.valor) if item.valor else 0
                ws.cell(row=current_row, column=11).value = float(item.total) if item.total else 0
                
                if cont == 0:
                   ws.cell(row=current_row, column=12).value = float(faturamento.total) if faturamento.total else 0   
                   ws.cell(row=current_row, column=13).value = float(faturamento.valor_imposto) if faturamento.valor_imposto else 0
                   ws.cell(row=current_row, column=14).value = float(faturamento.valor_comissao) if faturamento.valor_comissao else 0
                   ws.cell(row=current_row, column=15).value = valor_liquido
                   ws.cell(row=current_row, column=16).value = faturamento.data_fechamento.strftime('%d/%m/%Y') if faturamento.data_fechamento else ''
                   
                   ws.cell(row=current_row, column=17).value = faturamento.status or ''    
                cont += 1
                current_row += 1
        
        cont = 0 
        
        current_row += 1

    # Ajustar largura das colunas
    for column in ws.columns:
        max_length = 0
        column_letter = column[0].column_letter
        for cell in column:
            try:
                if len(str(cell.value)) > max_length:
                    max_length = len(str(cell.value))
            except:
                pass
        adjusted_width = (max_length + 2)
        ws.column_dimensions[column_letter].width = adjusted_width

    # Resposta HTTP
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = 'attachment; filename=repasses_fechados.xlsx'

    wb.save(response)
    return response


# Views para Serviços Disponíveis
def listar_servicos(request):
    """Lista todos os serviços disponíveis"""
    servicos = ServicoDisponivel.objects.all().order_by('codigo')

    # Filtros
    categoria = request.GET.get('categoria')
    ativo = request.GET.get('ativo')

    if categoria:
        servicos = servicos.filter(categoria__icontains=categoria)
    if ativo:
        if ativo == '1':
            servicos = servicos.filter(ativo=True)
        elif ativo == '0':
            servicos = servicos.filter(ativo=False)

    context = {
        'servicos': servicos,
        'filtros': {
            'categoria': categoria,
            'ativo': ativo,
        }
    }

    return render(request, 'faturamento_medico/listar_servicos.html', context)


def criar_servico(request):
    """Cria um novo serviço disponível"""
    if request.method == 'POST':
        form = ServicoDisponivelForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Serviço criado com sucesso!')
            return redirect('faturamento_medico:listar_servicos')
    else:
        form = ServicoDisponivelForm()

    context = {
        'form': form,
        'titulo': 'Criar Serviço Disponível'
    }

    return render(request, 'faturamento_medico/form_servico.html', context)


def editar_servico(request, pk):
    """Edita um serviço disponível existente"""
    servico = get_object_or_404(ServicoDisponivel, pk=pk)

    if request.method == 'POST':
        form = ServicoDisponivelForm(request.POST, instance=servico)
        if form.is_valid():
            form.save()
            messages.success(request, 'Serviço atualizado com sucesso!')
            return redirect('faturamento_medico:listar_servicos')
    else:
        form = ServicoDisponivelForm(instance=servico)

    context = {
        'form': form,
        'servico': servico,
        'titulo': 'Editar Serviço Disponível'
    }

    return render(request, 'faturamento_medico/form_servico.html', context)
def extrair_dados_documento(request):
    """View para extrair dados de documento usando Gemini via AJAX"""
    if request.method == 'POST':
        documento = request.FILES.get('documento')
        if documento:
            dados = processar_arquivos_com_gemini([documento])
            logger.info(f"Dados extraídos para debug: {dados}")
            return JsonResponse(dados)
    return JsonResponse({'error': 'Invalid request'}, status=400)


def extrair_dados_documento_ocr(request):
    """View para extrair dados de documento usando OCR via AJAX"""
    if request.method == 'POST':
        documento = request.FILES.get('documento')
        if documento:
            dados = processar_arquivos_com_ocr([documento])
            logger.info(f"Dados extraídos via OCR para debug: {dados}")
            return JsonResponse(dados)
    return JsonResponse({'error': 'Invalid request'}, status=400)


def excluir_servico(request, pk):
    """Exclui um serviço disponível"""
    servico = get_object_or_404(ServicoDisponivel, pk=pk)

    if request.method == 'POST':
        servico.delete()
        messages.success(request, 'Serviço excluído com sucesso!')
        return redirect('faturamento_medico:listar_servicos')

    context = {
        'servico': servico,
    }

    return render(request, 'faturamento_medico/confirmar_exclusao_servico.html', context)


def carregar_tabelas_por_cabecalho(request, cabecalho_id):
    """View AJAX para carregar tabelas por cabeçalho"""
    try:
        from servicos_medicos.models import Cabecalho, TabelaPreco
        cabecalho = Cabecalho.objects.get(id=cabecalho_id)
        tabelas = TabelaPreco.objects.filter(cabecalho=cabecalho).select_related('codigo_servico')
        data = []
        for tabela in tabelas:
            data.append({
                'id': tabela.id,
                'codigo': tabela.codigo_servico.codigo,
                'servico': tabela.codigo_servico.servicos,
                'porte': tabela.codigo_servico.porte_anestesico,
                'preco_apartamento': str(tabela.preco_apartamento),
                'preco_enfermaria': str(tabela.preco_enfermaria),
                'display': f"{tabela.codigo_servico} - {tabela.preco_apartamento}/{tabela.preco_enfermaria}"
            })
        return JsonResponse({'success': True, 'tabelas': data})
    except Cabecalho.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Cabeçalho não encontrado'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


def buscar_servicos(request):
    """View AJAX para buscar serviços por código"""
    query = request.GET.get('q', '')
    if len(query) >= 3:  # Buscar a partir de 3 caracteres
        from servicos_medicos.models import ServicosMedicos
        servicos = ServicosMedicos.objects.filter(codigo__icontains=query)[:10]  # Limitar a 10 resultados
        data = []
        for servico in servicos:
            data.append({
                'codigo': servico.codigo,
                'servico': servico.servicos,
                'porte': servico.porte_anestesico
            })
        return JsonResponse({'success': True, 'servicos': data})
    return JsonResponse({'success': True, 'servicos': []})


def buscar_servicos_por_descricao(request):
    """View AJAX para buscar serviços por descrição"""
    query = request.GET.get('q', '')
    if len(query) >= 3:  # Buscar a partir de 3 caracteres
        from servicos_medicos.models import ServicosMedicos
        servicos = ServicosMedicos.objects.filter(servicos__icontains=query)[:10]  # Limitar a 10 resultados
        data = []
        for servico in servicos:
            data.append({
                'codigo': servico.codigo,
                'servico': servico.servicos,
                'porte': servico.porte_anestesico
            })
        return JsonResponse({'success': True, 'servicos': data})
    return JsonResponse({'success': True, 'servicos': []})


def buscar_precos_servico(request, cabecalho_id, codigo_servico):
    """View AJAX para buscar preços de um serviço em um cabeçalho"""
    try:
        from servicos_medicos.models import Cabecalho, TabelaPreco, ServicosMedicos
        cabecalho = Cabecalho.objects.get(id=cabecalho_id)
        servico = ServicosMedicos.objects.get(codigo=codigo_servico)
        tabela = TabelaPreco.objects.filter(
            cabecalho=cabecalho,
            codigo_servico=servico
        ).first()
        if tabela:
            return JsonResponse({
                'success': True,
                'preco_apartamento': str(tabela.preco_apartamento),
                'preco_enfermaria': str(tabela.preco_enfermaria)
            })
        else:
            return JsonResponse({
                'success': True,
                'preco_apartamento': '0.00',
                'preco_enfermaria': '0.00'
            })
    except (Cabecalho.DoesNotExist, ServicosMedicos.DoesNotExist):
        return JsonResponse({'success': False, 'error': 'Cabeçalho ou serviço não encontrado'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


def selecionar_lote_imprimir(request):
    """View para selecionar lote para imprimir relatório (apenas lotes não baixados)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    if request.method == 'POST' and request.POST.get('acao') == 'marcar_baixado':
        lote_id_raw = (request.POST.get('lote_baixado_id') or '').strip()
        if not lote_id_raw:
            messages.error(request, 'Informe o número do lote.')
            return redirect('faturamento_medico:selecionar_lote_imprimir')
        try:
            lote = Lote.objects.get(pk=int(lote_id_raw), empresa_id=empresa_id)
        except (TypeError, ValueError, Lote.DoesNotExist):
            messages.error(request, 'Lote não encontrado.')
            return redirect('faturamento_medico:selecionar_lote_imprimir')
        if lote.baixado:
            messages.info(request, f'Lote {lote.id} já estava marcado como baixado.')
        else:
            lote.baixado = True
            lote.save(update_fields=['baixado', 'data_atualizacao'])
            messages.success(request, f'Lote {lote.id} marcado como baixado e removido da lista de impressão.')
        return redirect('faturamento_medico:selecionar_lote_imprimir')

    lotes = (
        Lote.objects.filter(empresa_id=empresa_id, baixado=False)
        .prefetch_related('linhas_extrato_pagamento')
        .order_by('-id')
        .distinct()
    )
    from faturamento_medico.lote_utils import agrupar_lotes_para_impressao

    lotes_grupo = agrupar_lotes_para_impressao(lotes)
    context = {'lotes': lotes, 'lotes_grupo': lotes_grupo}
    return render(request, 'faturamento_medico/selecionar_lote_imprimir.html', context)


def imprimir_lote(request, lote_id):
    """View para imprimir relatório de lote em HTML (layout padrão)."""
    from faturamento_medico.lote_utils import parse_lote_ids

    lote_ids_raw = request.GET.get('lote_ids') or request.GET.get('lote_id')
    if lote_id == 0:
        if not lote_ids_raw:
            return HttpResponse('Lote não selecionado')
    elif not lote_ids_raw:
        lote_ids_raw = str(lote_id)

    lote_ids = parse_lote_ids(lote_ids_raw)
    if not lote_ids:
        return HttpResponse('Lote não selecionado')

    empresa_id = request.GET.get('empresa_id') or request.session.get('empresa_id')
    if not empresa_id:
        return HttpResponse('Sessão expirada. Faça login novamente.')

    from .lote_relatorio import montar_contexto_relatorio_lote

    try:
        context = montar_contexto_relatorio_lote(
            lote_ids[0], empresa_id, layout='padrao', lote_ids=lote_ids,
        )
    except Lote.DoesNotExist:
        return HttpResponse('Lote não encontrado')
    except PermissionError:
        return HttpResponse('Acesso negado')

    return render(request, 'faturamento_medico/imprimir_lote.html', context)


def imprimir_lote_convenio_publico(request, lote_id):
    """Relatório de lote — layout para FUSEX, PM, Bombeiro e PP Saúde."""
    from faturamento_medico.lote_utils import parse_lote_ids

    lote_ids_raw = request.GET.get('lote_ids') or request.GET.get('lote_id')
    if lote_id == 0:
        if not lote_ids_raw:
            return HttpResponse('Lote não selecionado')
    elif not lote_ids_raw:
        lote_ids_raw = str(lote_id)

    lote_ids = parse_lote_ids(lote_ids_raw)
    if not lote_ids:
        return HttpResponse('Lote não selecionado')

    empresa_id = request.GET.get('empresa_id') or request.session.get('empresa_id')
    if not empresa_id:
        return HttpResponse('Sessão expirada. Faça login novamente.')

    from .lote_relatorio import montar_contexto_relatorio_lote

    try:
        context = montar_contexto_relatorio_lote(
            lote_ids[0], empresa_id, layout='publico', lote_ids=lote_ids,
        )
    except Lote.DoesNotExist:
        return HttpResponse('Lote não encontrado')
    except PermissionError:
        return HttpResponse('Acesso negado')

    return render(request, 'faturamento_medico/imprimir_lote_convenio_publico.html', context)


def exportar_lote_convenio_publico_excel(request, lote_id=0):
    """Exporta o relatório convênio público (FUSEX, PM, etc.) para Excel."""
    from faturamento_medico.lote_utils import parse_lote_ids
    from .lote_relatorio import montar_contexto_relatorio_lote, montar_workbook_lote_publico

    lote_ids_raw = request.GET.get('lote_ids') or request.GET.get('lote_id')
    if lote_id == 0:
        if not lote_ids_raw:
            return HttpResponse('Lote não selecionado', status=400)
    elif not lote_ids_raw:
        lote_ids_raw = str(lote_id)

    lote_ids = parse_lote_ids(lote_ids_raw)
    if not lote_ids:
        return HttpResponse('Lote não selecionado', status=400)

    empresa_id = request.GET.get('empresa_id') or request.session.get('empresa_id')
    if not empresa_id:
        return HttpResponse('Sessão expirada. Faça login novamente.', status=403)

    try:
        context = montar_contexto_relatorio_lote(
            lote_ids[0], empresa_id, layout='publico', lote_ids=lote_ids,
        )
    except Lote.DoesNotExist:
        return HttpResponse('Lote não encontrado', status=404)
    except PermissionError:
        return HttpResponse('Acesso negado', status=403)

    wb = montar_workbook_lote_publico(context)
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    convenio_slug = re.sub(r'[^\w\-]+', '_', (context.get('convenio_nome') or 'convenio').strip())[:30]
    nome_arquivo = f'controle_exames_{convenio_slug}_lote_{context["lote"].id}.xlsx'
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = content_disposition_header(
        as_attachment=True,
        filename=nome_arquivo,
    )
    return response


def imprimir_repasses_fechados(request):
    """View para imprimir relatório de repasses fechados em HTML"""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return HttpResponse('Sessão expirada. Faça login novamente.')

    # Aplicar os mesmos filtros da view de fechamento_repasse
    data_inicio = request.GET.get('data_inicio')
    data_fim = request.GET.get('data_fim')
    convenios = request.GET.getlist('convenio')
    data_fechamento = request.GET.get('data_fechamento')
    anestesista = request.GET.get('anestesista')
    codigo_relatorio = request.GET.get('codigo_relatorio', '')

    # Query base - apenas faturamentos fechados com anestesista
    faturamentos = FaturamentoMedico.objects.filter(
        empresa_id=empresa_id,
        data_fechamento__isnull=False,
        anestesista__isnull=False
    ).exclude(anestesista='').order_by('anestesista', 'data_fechamento', 'nome')

    # Aplicar filtros
    if data_inicio:
        faturamentos = faturamentos.filter(data_fechamento__gte=data_inicio)
    if data_fim:
        faturamentos = faturamentos.filter(data_fechamento__lte=data_fim)
    if convenios:
        q_objects = Q()
        for conv in convenios:
            if conv:
                q_objects |= _q_convenio_filtro(conv)
        faturamentos = faturamentos.filter(q_objects)
    if anestesista:
        faturamentos = faturamentos.filter(anestesista__icontains=anestesista)
    faturamentos = _aplicar_filtro_codigo_relatorio(faturamentos, codigo_relatorio)

    # Agrupar por anestesista
    repasses_por_anestesista = {}
    total_geral = 0
    total_imposto_geral = 0
    total_comissao_geral = 0
    total_liquido_geral = 0

    for faturamento in faturamentos:
        anestesista_nome = faturamento.anestesista or 'Sem Anestesista'
        if anestesista_nome not in repasses_por_anestesista:
            repasses_por_anestesista[anestesista_nome] = {
                'repasses': [],
                'total_valor_total': 0,
                'total_valor_imposto': 0,
                'total_valor_comissao': 0,
                'total_valor_liquido': 0,
            }

        # Calcular valores
        valor_total = float(faturamento.total or 0)
        valor_imposto = float(faturamento.valor_imposto or 0)
        valor_comissao = float(faturamento.valor_comissao or 0)
        valor_liquido = valor_total - valor_imposto - valor_comissao

        repasse_info = {
            'faturamento': faturamento,
            'valor_total': valor_total,
            'valor_imposto': valor_imposto,
            'valor_comissao': valor_comissao,
            'valor_liquido': valor_liquido,
        }

        repasses_por_anestesista[anestesista_nome]['repasses'].append(repasse_info)
        repasses_por_anestesista[anestesista_nome]['total_valor_total'] += valor_total
        repasses_por_anestesista[anestesista_nome]['total_valor_imposto'] += valor_imposto
        repasses_por_anestesista[anestesista_nome]['total_valor_comissao'] += valor_comissao
        repasses_por_anestesista[anestesista_nome]['total_valor_liquido'] += valor_liquido

        # Acumuladores gerais
        total_geral += valor_total
        total_imposto_geral += valor_imposto
        total_comissao_geral += valor_comissao
        total_liquido_geral += valor_liquido

    empresa = Empresa.objects.get(id=empresa_id)

    # Calcular período
    from django.db.models import Min, Max
    periodo_inicio = faturamentos.aggregate(min_data=Min('data_fechamento'))['min_data']
    periodo_fim = faturamentos.aggregate(max_data=Max('data_fechamento'))['max_data']

    context = {
        'empresa': empresa,
        'periodo_inicio': periodo_inicio,
        'periodo_fim': periodo_fim,
        'repasses_por_anestesista': repasses_por_anestesista,
        'total_geral': total_geral,
        'total_imposto_geral': total_imposto_geral,
        'total_comissao_geral': total_comissao_geral,
        'total_liquido_geral': total_liquido_geral,
        'filtros': {
            'data_inicio': data_inicio,
            'data_fim': data_fim,
            'convenio': convenios,
            'data_fechamento': data_fechamento,
            'anestesista': anestesista,
        }
    }

    return render(request, 'faturamento_medico/imprimir_repasses_fechados.html', context)


def carregar_precos_por_cabecalho(request, cabecalho_id):
    """View AJAX para carregar preços por cabeçalho"""
    try:
        from servicos_medicos.models import Cabecalho, TabelaPreco
        cabecalho = Cabecalho.objects.get(id=cabecalho_id)
        # Pegar os preços do primeiro serviço ou calcular médias, mas como são por serviço, talvez mostrar uma mensagem
        tabelas = TabelaPreco.objects.filter(cabecalho=cabecalho)
        if tabelas.exists():
            # Como os preços variam por serviço, talvez mostrar uma mensagem ou os preços do primeiro
            preco_apartamento = tabelas.first().preco_apartamento
            preco_enfermaria = tabelas.first().preco_enfermaria
            return JsonResponse({
                'success': True,
                'preco_apartamento': str(preco_apartamento),
                'preco_enfermaria': str(preco_enfermaria)
            })
        else:
            return JsonResponse({'success': False, 'error': 'Nenhuma tabela encontrada'})
    except Cabecalho.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Cabeçalho não encontrado'})
    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)})


def gerar_lote(request):
    """View para gerar lote a partir dos faturamentos selecionados"""
    logger.info("Iniciando gerar_lote")
    empresa_id = request.session.get('empresa_id')
    logger.info(f"Empresa ID da sessão: {empresa_id}")
    if not empresa_id:
        logger.warning("Empresa não encontrada na sessão")
        messages.error(request, 'Empresa não encontrada na sessão.')
        return _redirect_ftlistar_com_filtros_sessao(request)

    if request.method == 'POST':
        logger.info("Método POST detectado")
        faturamento_ids = request.POST.getlist('faturamentos_selecionados')
        lote_existente_id = request.POST.get('lote_existente')
        logger.info(f"Faturamento IDs selecionados: {faturamento_ids}")
        logger.info(f"Lote existente: {lote_existente_id}")

        if not faturamento_ids:
            logger.warning("Nenhum faturamento selecionado")
            messages.error(request, 'Selecione pelo menos um faturamento para gerar o lote.')
            return _redirect_ftlistar_com_filtros_sessao(request)

        # Buscar faturamentos selecionados
        faturamentos = FaturamentoMedico.objects.filter(
            id__in=faturamento_ids,
            empresa_id=empresa_id
        )
        logger.info(f"Faturamentos encontrados: {faturamentos.count()}")

        if not faturamentos.exists():
            logger.warning("Nenhum faturamento encontrado para os IDs")
            messages.error(request, 'Nenhum faturamento encontrado.')
            return _redirect_ftlistar_com_filtros_sessao(request)

        if lote_existente_id:
            # Adicionar a lote existente
            try:
                lote_existente = Lote.objects.get(id=lote_existente_id, empresa_id=empresa_id)
                logger.info(f"Adicionando a lote existente: {lote_existente.id}")
            except Lote.DoesNotExist:
                logger.error(f"Lote existente não encontrado: {lote_existente_id}")
                messages.error(request, 'Lote selecionado não encontrado.')
                return _redirect_ftlistar_com_filtros_sessao(request)

            if not lote_existente.aberto_para_adicionar():
                messages.error(request, 'Este lote já foi finalizado/baixado e não aceita novos faturamentos.')
                return _redirect_ftlistar_com_filtros_sessao(request)

            # Verificar se os faturamentos têm o mesmo convênio do lote
            faturamentos_diferente_convenio = faturamentos.exclude(convenio=lote_existente.convenio)
            if faturamentos_diferente_convenio.exists():
                logger.warning(f"Faturamentos com convênio diferente: {[f.id for f in faturamentos_diferente_convenio]}")
                messages.error(request, 'Todos os faturamentos devem ter o mesmo convênio do lote selecionado.')
                return _redirect_ftlistar_com_filtros_sessao(request)

            # Filtrar faturamentos elegíveis (pendente, sem lote interno)
            ids_internos = ids_lotes_internos(empresa_id)
            faturamentos_validos = [
                f for f in faturamentos
                if faturamento_elegivel_lote(f, ids_internos=ids_internos)
            ]
            faturamentos_invalidos = [
                f for f in faturamentos if f not in faturamentos_validos
            ]

            if faturamentos_invalidos:
                logger.warning(f"Faturamentos inelegíveis: {[f.id for f in faturamentos_invalidos]}")
                messages.warning(
                    request,
                    'Somente faturamentos pendentes, conferidos e sem lote interno podem entrar em lotes.',
                )

            if not faturamentos_validos:
                logger.warning("Nenhum faturamento válido para adicionar")
                messages.error(request, 'Nenhum faturamento válido para adicionar ao lote.')
                return _redirect_ftlistar_com_filtros_sessao(request)

            # Atualizar os faturamentos com o ID do lote e status aguardando pagamento
            fat_ids = [f.id for f in faturamentos_validos]
            try:
                updated = FaturamentoMedico.objects.filter(id__in=fat_ids).update(
                    lote=str(lote_existente.id), status='aguardando_pagamento'
                )
                for fat in FaturamentoMedico.objects.filter(id__in=fat_ids):
                    marcar_itens_faturamento_lote_ok(fat)
                logger.info(f"Faturamentos adicionados ao lote {lote_existente.id}: {updated}")
            except Exception as e:
                logger.error(f"Erro ao adicionar faturamentos ao lote {lote_existente.id}: {e}")
                messages.error(request, f'Erro ao adicionar faturamentos ao lote: {e}')
                return _redirect_ftlistar_com_filtros_sessao(request)

            # Atualizar o total do lote
            try:
                lote_existente.atualizar_total()
                lote_existente.sincronizar_extrato_pagamento()
                logger.info(f"Total do lote {lote_existente.id} atualizado: {lote_existente.total_lote}")
            except Exception as e:
                logger.error(f"Erro ao atualizar total do lote {lote_existente.id}: {e}")
                messages.error(request, f'Erro ao atualizar total do lote: {e}')
                return _redirect_ftlistar_com_filtros_sessao(request)

            url = _url_ftlistar_com_filtros_sessao(request)
            return HttpResponse(
                f'<script>alert("Faturamentos adicionados ao lote {lote_existente.id} com sucesso!"); '
                f'window.location.href = "{url}";</script>'
            )
        else:
            # Criar novo lote
            ids_internos = ids_lotes_internos(empresa_id)
            faturamentos_sem_lote = [
                f for f in faturamentos
                if faturamento_elegivel_lote(f, ids_internos=ids_internos)
            ]
            faturamentos_com_lote = [
                f for f in faturamentos if f not in faturamentos_sem_lote
            ]

            if faturamentos_com_lote:
                logger.warning(f"Alguns faturamentos inelegíveis: {[f.id for f in faturamentos_com_lote]}")
                messages.warning(
                    request,
                    'Alguns faturamentos selecionados já estão em lote interno ou não estão conferidos.',
                )

            if not faturamentos_sem_lote:
                logger.warning("Nenhum faturamento elegível encontrado")
                messages.error(request, 'Nenhum faturamento elegível para gerar lote.')
                return _redirect_ftlistar_com_filtros_sessao(request)

            faturamentos = faturamentos_sem_lote
            logger.info(f"Faturamentos elegíveis: {len(faturamentos)}")

            # Agrupar faturamentos por convênio
            faturamentos_por_convenio = {}
            for fat in faturamentos:
                convenio = fat.convenio or 'Sem Convênio'
                if convenio not in faturamentos_por_convenio:
                    faturamentos_por_convenio[convenio] = []
                faturamentos_por_convenio[convenio].append(fat)

            logger.info(f"Faturamentos agrupados por convênio: { {k: len(v) for k, v in faturamentos_por_convenio.items()} }")

            lotes_criados = []
            for convenio, fats in faturamentos_por_convenio.items():
                logger.info(f"Criando lote para convênio: {convenio}")

                # Criar o lote
                try:
                    lote = Lote.objects.create(
                        empresa_id=empresa_id,
                        convenio=convenio if convenio != 'Sem Convênio' else None
                    )
                    logger.info(f"Lote criado: {lote.id} para convênio {convenio}")
                except Exception as e:
                    logger.error(f"Erro ao criar lote para convênio {convenio}: {e}")
                    messages.error(request, f'Erro ao criar lote para convênio {convenio}: {e}')
                    continue

                # Atualizar os faturamentos com o ID do lote e status aguardando pagamento
                fat_ids = [f.id for f in fats]
                try:
                    updated = FaturamentoMedico.objects.filter(id__in=fat_ids).update(
                        lote=str(lote.id), status='aguardando_pagamento'
                    )
                    for fat in FaturamentoMedico.objects.filter(id__in=fat_ids):
                        marcar_itens_faturamento_lote_ok(fat)
                    logger.info(f"Faturamentos atualizados para lote {lote.id}: {updated}")
                except Exception as e:
                    logger.error(f"Erro ao atualizar faturamentos para lote {lote.id}: {e}")
                    messages.error(request, f'Erro ao atualizar faturamentos para lote {lote.id}: {e}')
                    continue

                # Atualizar o total do lote
                try:
                    lote.atualizar_total()
                    lote.sincronizar_extrato_pagamento()
                    logger.info(f"Total do lote {lote.id} atualizado: {lote.total_lote}")
                except Exception as e:
                    logger.error(f"Erro ao atualizar total do lote {lote.id}: {e}")
                    messages.error(request, f'Erro ao atualizar total do lote {lote.id}: {e}')
                    continue

                lotes_criados.append(lote.id)

            if lotes_criados:
                url = _url_ftlistar_com_filtros_sessao(request)
                logger.info(f"Lotes criados: {lotes_criados}")
                lotes_str = ', '.join(map(str, lotes_criados))
                return HttpResponse(
                    f'<script>alert("Lotes gerados com sucesso: {lotes_str}"); '
                    f'window.location.href = "{url}";</script>'
                )
            else:
                logger.warning("Nenhum lote foi criado")
                messages.error(request, 'Nenhum lote foi criado.')
                return _redirect_ftlistar_com_filtros_sessao(request)

    logger.info("Método não é POST, redirecionando")
    return _redirect_ftlistar_com_filtros_sessao(request)


def vincular_lote_protocolo(request):
    """Vincula guias selecionadas usando lote e protocolo já informados no faturamento (convênio externo)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return _redirect_ftlistar_com_filtros_sessao(request)

    if request.method != 'POST':
        return _redirect_ftlistar_com_filtros_sessao(request)

    faturamento_ids = request.POST.getlist('faturamentos_selecionados')
    if not faturamento_ids:
        messages.error(request, 'Selecione pelo menos um faturamento para vincular lote e protocolo.')
        return _redirect_ftlistar_com_filtros_sessao(request)

    try:
        ids = [int(x) for x in faturamento_ids]
    except (TypeError, ValueError):
        messages.error(request, 'Seleção inválida.')
        return _redirect_ftlistar_com_filtros_sessao(request)

    from faturamento_medico.services.gerar_lotes_geap import (
        preencher_lote_protocolo_faturamentos,
        vincular_lote_protocolo_selecionados,
    )

    lote_convenio = (request.POST.get('lote_convenio') or '').strip()
    protocolo = (request.POST.get('protocolo') or '').strip()
    guia = (request.POST.get('guia') or '').strip()
    if lote_convenio or protocolo or guia:
        preenchidos = preencher_lote_protocolo_faturamentos(
            empresa_id=empresa_id,
            faturamento_ids=ids,
            lote_convenio=lote_convenio,
            protocolo=protocolo,
            guia=guia,
        )
        if preenchidos:
            messages.info(
                request,
                f'Dados informados em {preenchidos} faturamento(s) antes da vinculação.',
            )

    stats = vincular_lote_protocolo_selecionados(empresa_id=empresa_id, faturamento_ids=ids)
    if stats['lotes_criados']:
        lotes_str = ', '.join(str(x) for x in stats['lotes_criados'])
        messages.success(
            request,
            f"Vinculados {stats['faturamentos']} guia(s) em {stats['grupos']} lote(s)/protocolo(s): {lotes_str}.",
        )
    else:
        messages.warning(request, 'Nenhum lote vinculado. Verifique conferência, lote e protocolo nos faturamentos.')

    for err in stats.get('erros') or []:
        messages.info(request, err)

    return _redirect_ftlistar_com_filtros_sessao(request)


def importar_unimed(request):
    """View para importar relatório UNIMED (.txt ou .pdf)."""
    import html
    import logging

    from django.http import HttpResponse
    from django.urls import reverse

    logger = logging.getLogger(__name__)

    def _html_fallback(erro: str = '', aviso: str = '') -> HttpResponse:
        voltar = reverse('faturamento_medico:ftlistar')
        partes = ['<h1>Importar Relatório UNIMED</h1>']
        if erro:
            partes.append(f'<p style="color:#b00020"><strong>Falha:</strong> {html.escape(erro)}</p>')
        if aviso:
            partes.append(f'<p>{html.escape(aviso)}</p>')
        partes.append(
            f'<p><a href="{reverse("faturamento_medico:importar_unimed")}">Tentar novamente</a>'
            f' · <a href="{voltar}">Voltar aos faturamentos</a></p>'
        )
        return HttpResponse(
            '<!DOCTYPE html><html lang="pt"><head><meta charset="utf-8">'
            '<title>Importar UNIMED</title></head><body>'
            + ''.join(partes)
            + '</body></html>',
            content_type='text/html; charset=utf-8',
            status=200,
        )

    def _redirect_com_erro(msg: str):
        messages.error(request, msg)
        return redirect('faturamento_medico:importar_unimed')

    def _render_importar(**extra):
        context = {
            'titulo': 'Importar Relatório UNIMED',
            'codigo_relatorio': request.POST.get('codigo_relatorio', '') if request.method == 'POST' else '',
        }
        context.update(extra)
        try:
            return render(request, 'faturamento_medico/importar_unimed.html', context)
        except Exception as exc:
            logger.exception('Template importar UNIMED indisponível')
            return _html_fallback(erro=extra.get('erro_importacao') or str(exc))

    try:
        empresa_id = request.session.get('empresa_id')
        if not empresa_id:
            messages.error(request, 'Empresa não encontrada na sessão.')
            return redirect('faturamento_medico:ftlistar')

        if request.method == 'POST':
            try:
                from faturamento_medico.services.importar_unimed import (
                    parse_unimed_pdf,
                    parse_unimed_txt,
                    parse_unimed_xlsx,
                    persistir_unimed,
                )
            except Exception as exc:
                logger.exception('Módulo importar_unimed indisponível')
                return _redirect_com_erro(f'Módulo de importação indisponível: {exc}')

            arquivo = request.FILES.get('arquivo')
            if not arquivo:
                return _redirect_com_erro('Selecione um arquivo para importar.')

            nome = (arquivo.name or '').lower()
            codigo_relatorio = (request.POST.get('codigo_relatorio') or '').strip()
            try:
                avisos_import: list[str] = []
                if nome.endswith('.pdf'):
                    grupos, servicos_unicos, avisos_import = parse_unimed_pdf(arquivo.read())
                elif nome.endswith('.txt'):
                    raw = arquivo.read()
                    try:
                        content = raw.decode('utf-8')
                    except UnicodeDecodeError:
                        content = raw.decode('latin-1')
                    grupos, servicos_unicos = parse_unimed_txt(content)
                elif nome.endswith(('.xlsx', '.xlsm')):
                    if not codigo_relatorio:
                        return _redirect_com_erro('Informe o Código Relatório antes de importar o Excel.')
                    grupos, servicos_unicos = parse_unimed_xlsx(arquivo.read())
                else:
                    return _redirect_com_erro('Formato não suportado. Use arquivo .txt, .pdf ou .xlsx.')

                if codigo_relatorio:
                    for dados in grupos.values():
                        dados['cod_rel'] = codigo_relatorio

                if not grupos:
                    detalhe = '\n'.join(avisos_import) if avisos_import else ''
                    msg = (
                        'Nenhum registro encontrado no arquivo. '
                        'Verifique se é o relatório UNIMED «Produção» (.txt, .xlsx ou .pdf).'
                    )
                    if detalhe:
                        msg = f'{msg}\n\n{detalhe}'
                    return _redirect_com_erro(msg)

                servicos_criados, faturamentos_criados, itens_criados = persistir_unimed(
                    grupos, servicos_unicos, empresa_id, codigo_relatorio=codigo_relatorio
                )

                for aviso in avisos_import:
                    messages.info(request, aviso)

                messages.success(
                    request,
                    f'Importação concluída! {servicos_criados} serviços criados, '
                    f'{faturamentos_criados} faturamentos criados, {itens_criados} itens de serviço criados.',
                )

            except ValueError as e:
                logger.warning('Importação UNIMED rejeitada (%s): %s', nome, e)
                return _redirect_com_erro(str(e))
            except Exception as e:
                logger.exception('Falha na importação UNIMED (%s)', nome)
                from django.db import IntegrityError

                if isinstance(e, IntegrityError):
                    return _redirect_com_erro(
                        f'Erro ao gravar faturamento no banco: {e}. '
                        'Verifique se lote/guia já existem.'
                    )
                return _redirect_com_erro(str(e))

            return redirect('faturamento_medico:ftlistar')

        return _render_importar()
    except Exception as e:
        logger.exception('Erro inesperado na tela importar UNIMED')
        return _html_fallback(erro=str(e))


def importar_xml(request):
    """View para importar XML de NFSe"""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    if request.method == 'POST':
        arquivos = request.FILES.getlist('arquivos')
        if not arquivos:
            messages.error(request, 'Selecione pelo menos um arquivo XML para importar.')
            return redirect('faturamento_medico:importar_xml')

        try:
            import xml.etree.ElementTree as ET
            from servicos_medicos.models import ServicosMedicos

            faturamentos_criados = 0
            itens_criados = 0
            servicos_criados = 0
            servicos_unicos = set()

            for arquivo in arquivos:
                # Parse do XML
                content = arquivo.read().decode('utf-8')
                root = ET.fromstring(content)

                # Namespace do XML
                ns = {'nfse': 'http://www.abrasf.org.br/nfse.xsd'}

                # Encontrar o elemento Nfse
                nfse = root.find('.//nfse:Nfse', ns)
                if nfse is None:
                    continue

                inf_nfse = nfse.find('nfse:InfNfse', ns)
                if inf_nfse is None:
                    continue

                # Extrair dados básicos
                numero = inf_nfse.findtext('nfse:Numero', default='')
                data_emissao_str = inf_nfse.findtext('nfse:DataEmissao', default='')
                outras_info = inf_nfse.findtext('nfse:OutrasInformacoes', default='')

                # Valores NFSe
                valores_nfse = inf_nfse.find('nfse:ValoresNfse', ns)
                valor_liquido = 0.0
                if valores_nfse is not None:
                    valor_liquido_str = valores_nfse.findtext('nfse:ValorLiquidoNfse', default='0')
                    try:
                        valor_liquido = float(valor_liquido_str)
                    except:
                        valor_liquido = 0.0

                # Prestador
                prestador_servico = inf_nfse.find('nfse:PrestadorServico', ns)
                prestador_cnpj = ''
                prestador_razao = ''
                if prestador_servico is not None:
                    identificacao = prestador_servico.find('nfse:IdentificacaoPrestador', ns)
                    if identificacao is not None:
                        cpf_cnpj = identificacao.find('nfse:CpfCnpj', ns)
                        if cpf_cnpj is not None:
                            prestador_cnpj = cpf_cnpj.findtext('nfse:Cnpj', default='')
                    prestador_razao = prestador_servico.findtext('nfse:RazaoSocial', default='')

                # Tomador
                declaracao = inf_nfse.find('nfse:DeclaracaoPrestacaoServico', ns)
                tomador_nome = ''
                tomador_cpf = ''
                if declaracao is not None:
                    inf_declaracao = declaracao.find('nfse:InfDeclaracaoPrestacaoServico', ns)
                    if inf_declaracao is not None:
                        tomador = inf_declaracao.find('nfse:Tomador', ns)
                        if tomador is not None:
                            tomador_nome = tomador.findtext('nfse:RazaoSocial', default='')
                            identificacao_tomador = tomador.find('nfse:IdentificacaoTomador', ns)
                            if identificacao_tomador is not None:
                                cpf_cnpj_tomador = identificacao_tomador.find('nfse:CpfCnpj', ns)
                                if cpf_cnpj_tomador is not None:
                                    tomador_cpf = cpf_cnpj_tomador.findtext('nfse:Cpf', default='')

                        # Serviço
                        servico = inf_declaracao.find('nfse:Servico', ns)
                        if servico is not None:
                            discriminacao = servico.findtext('nfse:Discriminacao', default='')
                            item_lista = servico.findtext('nfse:ItemListaServico', default='')
                            codigo_cnae = servico.findtext('nfse:CodigoCnae', default='')
                            competencia_str = inf_declaracao.findtext('nfse:Competencia', default='')

                            # Valores do serviço
                            valores_servico = servico.find('nfse:Valores', ns)
                            valor_servicos = 0.0
                            if valores_servico is not None:
                                valor_servicos_str = valores_servico.findtext('nfse:ValorServicos', default='0')
                                try:
                                    valor_servicos = float(valor_servicos_str)
                                except:
                                    valor_servicos = 0.0

                            # Converter datas
                            data_emissao = None
                            try:
                                if data_emissao_str:
                                    data_emissao = datetime.fromisoformat(data_emissao_str.replace('Z', '+00:00'))
                            except:
                                data_emissao = timezone.now()

                            competencia = None
                            try:
                                if competencia_str:
                                    competencia = datetime.strptime(competencia_str, '%Y-%m-%d').date()
                            except:
                                competencia = data_emissao.date() if data_emissao else timezone.now().date()

                            # Criar faturamento
                            faturamento = FaturamentoMedico.objects.create(
                                empresa_id=empresa_id,
                                guia=numero,
                                nome=tomador_nome,
                                carteirinha=tomador_cpf,
                                data=competencia or timezone.now().date(),
                                data_autorizacao=data_emissao.date() if data_emissao else None,
                                total=valor_liquido,
                                convenio='NFSE',
                                codigo_relatorio='1',
                                status='pendente',
                                observacao=f"{discriminacao}\n{outras_info}".strip()
                            )

                            # Criar item de serviço
                            ItemServico.objects.create(
                                faturamento=faturamento,
                                codigo_servico=item_lista,
                                servico=discriminacao,
                                porte='',  # NFSe não tem porte anestésico
                                qt=1,
                                valor=valor_servicos,
                                total=valor_liquido
                            )
                            itens_criados += 1

                            # Adicionar serviço único para possível criação
                            servicos_unicos.add((item_lista, discriminacao))

                            faturamentos_criados += 1

            # Verificar e criar serviços não cadastrados
            for cod, desc in servicos_unicos:
                if cod and not ServicosMedicos.objects.filter(codigo=cod).exists():
                    ServicosMedicos.objects.create(
                        codigo=cod,
                        servicos=desc,
                        porte_anestesico=None
                    )
                    servicos_criados += 1

            messages.success(request, f'Importação XML concluída! {servicos_criados} serviços criados, {faturamentos_criados} faturamentos criados, {itens_criados} itens de serviço criados.')

        except Exception as e:
            messages.error(request, f'Erro durante a importação XML: {str(e)}')
            return redirect('faturamento_medico:importar_xml')

        return redirect('faturamento_medico:ftlistar')

    context = {
        'titulo': 'Importar XML NFSe'
    }

    return render(request, 'faturamento_medico/importar_xml.html', context)


RIS_HEADERS = [
    'Unidade',
    'Data',
    'Paciente',
    'Cartão Nacional de Saúde',
    'CPF',
    'Cor/Raça',
    'Idade',
    'E-mail',
    'Telefone',
    'Número do lote',
    'Procedimento',
    'Prioridade',
    'Horário de início',
    'Horário de fim',
    'Modalidade',
    'Valor',
    'Agendado via',
    'Acréscimo/Desconto',
    'Valor pago',
    'Observações de Pagamento',
    'Status do Agendamento',
    'Motivo Cancelamento/Desistência/Deleção',
    'Médico',
    'Médico solicitante',
    'Técnico',
    'Check-in por',
    'Agendado por',
    'Viabilidade',
    'Tag',
    'Indicação clínica',
    'Descrição',
]


def _parse_data_ris(valor):
    """Converte data do Excel RIS para date."""
    if valor is None or valor == '':
        return timezone.now().date()
    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    texto = str(valor).strip()
    for fmt in ('%d/%m/%Y', '%Y-%m-%d', '%d-%m-%Y'):
        try:
            return datetime.strptime(texto, fmt).date()
        except ValueError:
            continue
    return timezone.now().date()


def _parse_valor_ris(valor):
    """Converte valor monetário do Excel RIS para Decimal."""
    if valor is None or valor == '':
        return Decimal('0')
    if isinstance(valor, (int, float, Decimal)):
        return Decimal(str(valor))
    texto = str(valor).strip().replace('R$', '').replace(' ', '')
    if ',' in texto and '.' in texto:
        texto = texto.replace('.', '').replace(',', '.')
    elif ',' in texto:
        texto = texto.replace(',', '.')
    try:
        return Decimal(texto)
    except (InvalidOperation, ValueError):
        return Decimal('0')


def _celula_texto(valor, max_len=None):
    if valor is None:
        return ''
    texto = str(valor).strip()
    if max_len:
        return texto[:max_len]
    return texto


def baixar_modelo_ris(request):
    """Disponibiliza o modelo próprio RIS (.xlsx) para download."""
    from django.conf import settings
    import os

    caminho = os.path.join(
        settings.BASE_DIR,
        'faturamento_medico',
        'static',
        'faturamento_medico',
        'modelo_ris.xlsx',
    )
    if os.path.exists(caminho):
        with open(caminho, 'rb') as f:
            response = HttpResponse(
                f.read(),
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            )
            response['Content-Disposition'] = 'attachment; filename="modelo_ris.xlsx"'
            return response

    # Fallback: gera o modelo em memória
    wb = Workbook()
    ws = wb.active
    ws.title = 'Relatório'
    for i, header in enumerate(RIS_HEADERS, 1):
        ws.cell(1, i, header)
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="modelo_ris.xlsx"'
    return response


def baixar_modelo_unimed(request):
    """Modelo Excel para importação UNIMED (relatório Produção)."""
    from faturamento_medico.services.importar_unimed import (
        UNIMED_XLSX_HEADERS,
        UNIMED_XLSX_LINHA_CABECALHO,
    )

    wb = Workbook()
    ws = wb.active
    ws.title = 'Producao UNIMED'
    ws.cell(1, 1, 'Relatório UNIMED — Produção')
    ws.cell(2, 1, 'Linhas 1–4: cabeçalho do relatório (export UNIMED). Informe o Código Relatório na tela de importação.')
    header_font = Font(bold=True)
    linha_cab = UNIMED_XLSX_LINHA_CABECALHO
    for i, header in enumerate(UNIMED_XLSX_HEADERS, 1):
        cell = ws.cell(linha_cab, i, header)
        cell.font = header_font
    ws.freeze_panes = f'A{linha_cab + 1}'
    exemplo = [
        '12345', '67890', '111222333', 'NOME DO BENEFICIARIO', 'PLANO X',
        '401010', 'CONSULTA EM CONSULTORIO', 'A', '01/04/2026', '1',
        '100', '150,00', '150,00', '', '',
    ]
    for i, val in enumerate(exemplo, 1):
        ws.cell(linha_cab + 1, i, val)
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="modelo_unimed.xlsx"'
    return response


def renomear_guias_geap(request):
    """Renomeia PDFs de guias (DATA - CONVENIO - NOME) e devolve JSON para download."""
    import traceback

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return JsonResponse({'erro': 'Empresa não encontrada na sessão.'}, status=403)
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    if request.method == 'POST':
        try:
            arquivos = request.FILES.getlist('arquivos')
            if not arquivos:
                return JsonResponse({'erro': 'Selecione pelo menos um arquivo PDF.'}, status=400)

            convenio_padrao = (request.POST.get('convenio_padrao') or '').strip()
            anexar_no_sistema = request.POST.get('anexar_no_sistema', '1') != '0'
            from faturamento_medico.services.renomear_guias_geap import renomear_guias_geap_arquivos

            resultados = renomear_guias_geap_arquivos(
                arquivos,
                convenio_padrao=convenio_padrao,
                empresa_id=empresa_id,
                anexar_no_sistema=anexar_no_sistema,
            )
            ok_count = sum(1 for r in resultados if r.ok)
            anexo_count = sum(1 for r in resultados if r.anexo_ok)
            payload = {
                'ok_count': ok_count,
                'erro_count': len(resultados) - ok_count,
                'anexo_count': anexo_count,
                'resultados': [
                    {
                        'arquivo_original': r.arquivo_original,
                        'arquivo_novo': r.arquivo_novo,
                        'data_autorizacao': r.data_autorizacao,
                        'nome_beneficiario': r.nome_beneficiario,
                        'convenio': r.convenio,
                        'tipo_guia': r.tipo_guia,
                        'faturamento_id': r.faturamento_id,
                        'anexo_ok': r.anexo_ok,
                        'anexo_tentado': r.anexo_tentado,
                        'anexo_mensagem': r.anexo_mensagem,
                        'anexo_erro': r.anexo_erro,
                        'anexo_sugestoes': r.anexo_sugestoes,
                        'ok': r.ok,
                        'erro': r.erro,
                        # PDF já está no navegador — evita JSON gigante (timeout no Render)
                        'pdf_base64': '',
                    }
                    for r in resultados
                ],
            }
            return JsonResponse(payload)
        except Exception as exc:
            logger.exception('renomear_guias_geap POST falhou')
            return JsonResponse(
                {
                    'erro': (
                        'Erro ao processar os arquivos. '
                        'Tente menos PDFs por vez ou aguarde e repita.'
                    ),
                    'detalhe': str(exc),
                },
                status=500,
            )

    return render(
                    request,
        'faturamento_medico/renomear_guias_geap.html',
        {'titulo': 'Renomear Guias'},
    )


def buscar_faturamentos_guia(request):
    """Busca manual de faturamentos para vincular guia não encontrada."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'erro': 'Empresa não encontrada na sessão.'}, status=403)

    from faturamento_medico.services.vincular_guia_anexo import (
        buscar_faturamentos_manual,
        sugestao_para_dict,
    )

    termo = (request.GET.get('termo') or request.POST.get('termo') or '').strip()
    convenio = (request.GET.get('convenio') or request.POST.get('convenio') or '').strip()
    data_guia = (request.GET.get('data_guia') or request.POST.get('data_guia') or '').strip()

    if not termo and not convenio and not data_guia:
        return JsonResponse({'erro': 'Informe paciente, convênio ou data para buscar.'}, status=400)

    resultados = buscar_faturamentos_manual(
        empresa_id=empresa_id,
        termo=termo,
        convenio=convenio,
        data_guia_str=data_guia,
    )
    return JsonResponse({
        'resultados': [sugestao_para_dict(s) for s in resultados],
    })


def anexar_guia_manual(request):
    """Anexa PDF de guia a um faturamento escolhido manualmente."""
    import base64
    import json

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'erro': 'Empresa não encontrada na sessão.'}, status=403)

    if request.content_type and 'application/json' in request.content_type:
        try:
            payload = json.loads(request.body.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({'erro': 'JSON inválido.'}, status=400)
    else:
        payload = request.POST

    faturamento_id = payload.get('faturamento_id')
    nome_arquivo = (payload.get('nome_arquivo') or '').strip()
    pdf_base64 = (payload.get('pdf_base64') or '').strip()

    if not faturamento_id or not nome_arquivo or not pdf_base64:
        return JsonResponse({'erro': 'Dados incompletos para anexar a guia.'}, status=400)

    try:
        faturamento_id = int(faturamento_id)
        pdf_bytes = base64.b64decode(pdf_base64)
    except (ValueError, TypeError):
        return JsonResponse({'erro': 'Faturamento ou PDF inválido.'}, status=400)

    from faturamento_medico.services.vincular_guia_anexo import anexar_guia_por_faturamento_id

    resultado = anexar_guia_por_faturamento_id(
                    empresa_id=empresa_id,
        faturamento_id=faturamento_id,
        pdf_bytes=pdf_bytes,
        nome_arquivo=nome_arquivo,
    )
    if not resultado.ok:
        return JsonResponse({'ok': False, 'erro': resultado.erro}, status=400)

    return JsonResponse({
        'ok': True,
        'faturamento_id': resultado.faturamento_id,
        'mensagem': resultado.mensagem,
        'paciente': resultado.paciente,
        'data_procedimento': resultado.data_procedimento,
    })


def importar_ris(request):
    """View para importar relatório no modelo próprio RIS (.xlsx)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    if request.method == 'POST':
        arquivo = request.FILES.get('arquivo')
        if not arquivo:
            messages.error(request, 'Selecione um arquivo para importar.')
            return redirect('faturamento_medico:importar_ris')

        nome_arquivo = (arquivo.name or '').lower()
        if not nome_arquivo.endswith(('.xlsx', '.xlsm')):
            messages.error(request, 'Envie um arquivo Excel no modelo RIS (.xlsx).')
            return redirect('faturamento_medico:importar_ris')

        substituir_periodo = request.POST.get('substituir_periodo') == '1'

        import os
        import tempfile
        from faturamento_medico.services.importar_ris_planilha import importar_ris_planilha

        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(suffix='.xlsx', delete=False) as tmp:
                for chunk in arquivo.chunks():
                    tmp.write(chunk)
                tmp_path = tmp.name

            stats = importar_ris_planilha(
                empresa_id,
                tmp_path,
                substituir_periodo=substituir_periodo,
            )
            msg = (
                f'Importação RIS concluída! '
                f'{stats["faturamentos_criados"]} faturamentos criados, '
                f'{stats.get("faturamentos_atualizados", 0)} atualizados, '
                f'{stats["itens_criados"]} itens de serviço criados.'
            )
            if stats.get('apagados_antes'):
                msg += f' {stats["apagados_antes"]} faturamentos removidos antes da importação.'
            if stats.get('linhas_canceladas'):
                msg += (
                    f' {stats["linhas_canceladas"]} linhas Cancelado/Desistência/Deletado '
                    f'(disponíveis em Procedimentos Cancelados).'
                )
            if stats.get('linhas_ignoradas'):
                msg += f' {stats["linhas_ignoradas"]} linhas ignoradas (vazias).'
            messages.success(request, msg)
        except Exception as e:
            logger.exception('Erro ao importar relatório RIS')
            messages.error(request, f'Erro durante a importação RIS: {str(e)}')
            return redirect('faturamento_medico:importar_ris')
        finally:
            if tmp_path and os.path.isfile(tmp_path):
                os.unlink(tmp_path)

        return redirect('faturamento_medico:ftlistar')

    context = {
        'titulo': 'Importar Relatório RIS'
    }

    return render(request, 'faturamento_medico/importar_ris.html', context)


def sincronizar_medcloud(request):
    """Importa agendas concluídas e/ou links de laudo via API MedCloud."""
    empresa_id = request.session.get('empresa_id')
    try:
        empresa_id = int(empresa_id) if empresa_id is not None else None
    except (TypeError, ValueError):
        empresa_id = None

    if not empresa_id:
        messages.error(request, 'Selecione uma empresa antes de sincronizar com a MedCloud.')
        return redirect('faturamento_medico:ftlistar')

    empresa = get_object_or_404(Empresa, pk=empresa_id)
    hoje = timezone.localdate()
    convenios = Convenio.objects.filter(empresa_id=empresa_id).order_by('nome')

    if request.method == 'POST':
        from faturamento_medico.medcloud.client import MedcloudAPIError
        from faturamento_medico.medcloud.sync import (
            sincronizar_agendas_concluidas,
            sincronizar_links_laudos,
        )

        acao = (request.POST.get('acao') or 'ambos').strip()
        escopo = (request.POST.get('escopo') or 'todos').strip()
        convenio = (request.POST.get('convenio') or '').strip() or None

        def _parse_data_campo(nome, padrao):
            raw = (request.POST.get(nome) or '').strip()
            if not raw:
                return padrao
            try:
                return datetime.strptime(raw, '%Y-%m-%d').date()
            except ValueError:
                return padrao

        data_inicio = _parse_data_campo('data_inicio', hoje)
        data_fim = _parse_data_campo('data_fim', data_inicio)
        if data_fim < data_inicio:
            data_inicio, data_fim = data_fim, data_inicio

        partes_msg = []
        try:
            if acao in ('agendas', 'ambos'):
                stats = sincronizar_agendas_concluidas(
                    empresa,
                    data_inicio,
                    data_fim,
                    convenio_nome=convenio,
                    escopo=escopo,
                )
                partes_msg.append(
                    f'Agendas ({escopo}): {stats["listadas"]} listadas, '
                    f'{stats.get("importadas", stats.get("concluidas", 0))} importadas, '
                    f'{stats["criadas"]} criadas, {stats["atualizadas"]} atualizadas, '
                    f'{stats["ignoradas"]} ignoradas.'
                )
            if acao in ('laudos', 'ambos'):
                stats = sincronizar_links_laudos(
                    empresa,
                    data_inicio,
                    data_fim,
                    convenio_nome=convenio,
                )
                partes_msg.append(
                    f'Laudos: {stats["atualizados"]} links gravados, '
                    f'{stats["sem_laudo"]} ainda sem laudo, '
                    f'{stats["pulados_link_valido"]} já com link válido.'
                )
            messages.success(request, 'Sincronização MedCloud concluída. ' + ' '.join(partes_msg))
        except MedcloudAPIError as exc:
            messages.error(request, f'MedCloud: {exc}')
        except Exception as exc:
            logger.exception('Erro na sincronização MedCloud')
            messages.error(request, f'Erro na sincronização MedCloud: {exc}')

        return redirect('faturamento_medico:sincronizar_medcloud')

    context = {
        'titulo': 'Sincronizar MedCloud (API)',
        'convenios': convenios,
        'data_hoje': hoje.isoformat(),
    }
    return render(request, 'faturamento_medico/sincronizar_medcloud.html', context)


def toggle_conferencia_item(request, pk):
    """Marca/desmarca conferência de um item de serviço (AJAX)."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'erro': 'Método não permitido'}, status=405)

    empresa_id = request.session.get('empresa_id')
    try:
        empresa_id = int(empresa_id) if empresa_id is not None else None
    except (TypeError, ValueError):
        empresa_id = None

    item = get_object_or_404(ItemServico.objects.select_related('faturamento'), pk=pk)
    if empresa_id is not None and item.faturamento.empresa_id != empresa_id:
        return JsonResponse({'ok': False, 'erro': 'Sem permissão'}, status=403)

    status_anterior = (item.status_conferencia or '').strip() or 'PENDENTE'

    # Aceita estado explícito do checkbox; senão faz toggle
    conferido_param = request.POST.get('conferido')
    if conferido_param is not None:
        item.conferido = str(conferido_param).lower() in ('1', 'true', 'sim', 'yes')
    else:
        item.conferido = not item.conferido

    if item.conferido:
        if faturamento_tem_lote_interno(item.faturamento):
            item.status_conferencia = 'LOTE OK'
        else:
            item.status_conferencia = 'CONFERIDO'
    elif item.status_conferencia in ('CONFERIDO', 'LOTE OK'):
        item.status_conferencia = 'PENDENTE'

    item.save(update_fields=['conferido', 'status_conferencia', 'total'])
    status_novo = (item.status_conferencia or '').strip() or 'PENDENTE'
    if status_novo != status_anterior:
        registrar_log_status_conferencia_item(request, item, status_novo)
    status_label, status_css = item.status_conferencia_badge()
    return JsonResponse({
        'ok': True,
        'conferido': item.conferido,
        'status': status_label,
        'status_css': status_css,
    })


def alterar_status_conferencia_item(request, pk):
    """Altera manualmente o status de conferência (AJAX)."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'erro': 'Método não permitido'}, status=405)

    empresa_id = request.session.get('empresa_id')
    try:
        empresa_id = int(empresa_id) if empresa_id is not None else None
    except (TypeError, ValueError):
        empresa_id = None

    item = get_object_or_404(ItemServico.objects.select_related('faturamento'), pk=pk)
    if empresa_id is not None and item.faturamento.empresa_id != empresa_id:
        return JsonResponse({'ok': False, 'erro': 'Sem permissão'}, status=403)

    status_anterior = (item.status_conferencia or '').strip() or 'PENDENTE'
    status = request.POST.get('status') or ''
    status_label, status_css = item.aplicar_status_conferencia(status)
    status_novo = (item.status_conferencia or '').strip() or 'PENDENTE'
    if status_novo != status_anterior:
        registrar_log_status_conferencia_item(request, item, status_novo)
    return JsonResponse({
        'ok': True,
        'conferido': item.conferido,
        'status': status_label,
        'status_css': status_css,
    })


def observacao_status_outros_item(request, pk):
    """Consulta ou grava observação do faturamento quando status conferência é OUTROS."""
    empresa_id = request.session.get('empresa_id')
    try:
        empresa_id = int(empresa_id) if empresa_id is not None else None
    except (TypeError, ValueError):
        empresa_id = None

    item = get_object_or_404(ItemServico.objects.select_related('faturamento'), pk=pk)
    if empresa_id is not None and item.faturamento.empresa_id != empresa_id:
        return JsonResponse({'ok': False, 'erro': 'Sem permissão'}, status=403)

    if (item.status_conferencia or '').strip() != 'OUTROS':
        return JsonResponse(
            {'ok': False, 'erro': 'Observação disponível apenas com status OUTROS.'},
            status=400,
        )

    faturamento = item.faturamento

    if request.method == 'GET':
        return JsonResponse({
            'ok': True,
            'observacao': faturamento.observacao or '',
            'paciente': faturamento.nome or '',
        })

    if request.method != 'POST':
        return JsonResponse({'ok': False, 'erro': 'Método não permitido'}, status=405)

    observacao = (request.POST.get('observacao') or '').strip()
    if not observacao:
        return JsonResponse({'ok': False, 'erro': 'Informe a observação.'}, status=400)

    faturamento.observacao = observacao
    faturamento.save(update_fields=['observacao'])
    return JsonResponse({'ok': True, 'observacao': observacao})


def revelar_cpf_faturamento(request, pk):
    """Revela CPF completo após confirmação da senha do usuário logado."""
    if request.method != 'POST':
        return JsonResponse({'ok': False, 'erro': 'Método não permitido'}, status=405)

    if not request.user.is_authenticated:
        return JsonResponse({'ok': False, 'erro': 'Usuário não autenticado.'}, status=403)

    empresa_id = request.session.get('empresa_id')
    try:
        empresa_id = int(empresa_id) if empresa_id is not None else None
    except (TypeError, ValueError):
        empresa_id = None

    faturamento = get_object_or_404(FaturamentoMedico, pk=pk)
    if empresa_id is not None and faturamento.empresa_id != empresa_id:
        return JsonResponse({'ok': False, 'erro': 'Sem permissão'}, status=403)

    senha = (request.POST.get('senha') or '').strip()
    if not senha:
        return JsonResponse({'ok': False, 'erro': 'Informe sua senha.'}, status=400)

    if not request.user.check_password(senha):
        return JsonResponse({'ok': False, 'erro': 'Senha incorreta.'}, status=403)

    return JsonResponse({'ok': True, 'cpf': faturamento.cpf or ''})


def log_status_conferencia_item(request, pk):
    """Retorna o histórico de alterações do status de conferência (AJAX GET)."""
    empresa_id = request.session.get('empresa_id')
    try:
        empresa_id = int(empresa_id) if empresa_id is not None else None
    except (TypeError, ValueError):
        empresa_id = None

    item = get_object_or_404(ItemServico.objects.select_related('faturamento'), pk=pk)
    if empresa_id is not None and item.faturamento.empresa_id != empresa_id:
        return JsonResponse({'ok': False, 'erro': 'Sem permissão'}, status=403)

    logs = item.logs_status_conferencia.all()[:100]
    return JsonResponse({
        'ok': True,
        'logs': serializar_logs_status_conferencia(logs),
    })


def lancar_glosa_item(request, pk):
    """Registra glosa no procedimento e atualiza o total glosado no extrato do lote."""
    from emprestimos.sicoob_pdf import _dec

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    item = get_object_or_404(
        ItemServico.objects.select_related('faturamento'),
        pk=pk,
        faturamento__empresa_id=empresa_id,
    )
    faturamento = item.faturamento
    lote_ref = (faturamento.lote or '').strip()
    lote = None
    if lote_ref:
        try:
            lote = Lote.objects.filter(pk=int(lote_ref), empresa_id=empresa_id).first()
        except (TypeError, ValueError):
            lote = None

    if request.method == 'POST':
        valor_raw = (request.POST.get('valor_glosa') or '').strip()
        if not valor_raw:
            messages.error(request, 'Informe o valor da glosa.')
            return redirect('faturamento_medico:lancar_glosa_item', pk=pk)

        item.valor_glosa = _dec(valor_raw)

        data_rec_raw = (request.POST.get('data_recorrencia') or '').strip()
        if data_rec_raw:
            try:
                item.data_recorrencia = date.fromisoformat(data_rec_raw)
            except ValueError:
                messages.error(request, 'Data de recorrência inválida.')
                return redirect('faturamento_medico:lancar_glosa_item', pk=pk)
        else:
            item.data_recorrencia = None

        item.save(update_fields=['valor_glosa', 'data_recorrencia'])

        extrato = None
        if lote:
            extrato = lote.recalcular_glosa_extrato()
            messages.success(
                request,
                f'Glosa registrada. Total glosado do lote {lote.id} atualizado para R$ {_moeda_br(extrato.valor_glosado if extrato else item.valor_glosa)}.',
            )
        else:
            messages.warning(
                request,
                'Glosa registrada no procedimento, mas o faturamento não está vinculado a um lote — o extrato não foi atualizado.',
            )

        voltar = (request.POST.get('voltar') or '').strip()
        if voltar.startswith('/'):
            return redirect(voltar)
        return redirect('faturamento_medico:ftlistar')

    valor_item = item.total if item.total is not None else (item.valor or 0)
    context = {
        'titulo': 'Lançar Glosa — Procedimento',
        'item': item,
        'faturamento': faturamento,
        'lote': lote,
        'valor_item_fmt': _moeda_br(valor_item),
        'valor_glosa_fmt': _moeda_br(item.valor_glosa),
        'voltar': request.GET.get('next') or request.META.get('HTTP_REFERER') or '',
    }
    return render(request, 'faturamento_medico/lancar_glosa_item.html', context)


def listar_extrato_pagamento(request):
    """Lista extrato de pagamento importado por convênio."""
    from django.db.models import Sum

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    qs = ExtratoPagamentoConvenio.objects.filter(empresa_id=empresa_id)

    competencia = (request.GET.get('competencia') or '').strip()
    convenio = (request.GET.get('convenio') or '').strip()
    if competencia:
        qs = qs.filter(competencia=competencia)
    if convenio:
        qs = qs.filter(_q_convenio_filtro(convenio))

    totais = qs.aggregate(
        total_valor=Sum('valor'),
        total_glosado=Sum('valor_glosado'),
        total_liberado=Sum('valor_liberado'),
        total_retencoes=Sum('retencoes'),
        total_recebido=Sum('valor_recebido'),
    )

    competencias = (
        ExtratoPagamentoConvenio.objects.filter(empresa_id=empresa_id)
        .exclude(competencia='')
        .values_list('competencia', flat=True)
        .distinct()
        .order_by('-competencia')
    )

    linhas_qs = qs.order_by('-data_recebimento', '-competencia', 'lote')
    linhas = list(linhas_qs)
    totais['total_recebido'] = sum(l.valor_recebido_efetivo() for l in linhas)
    totais['total_diferenca'] = sum(l.diferenca_liquido_recebido() for l in linhas)
    totais['total_liquido'] = sum((l.liquido or 0) for l in linhas)

    context = {
        'titulo': 'Extrato de Pagamento — Convênio',
        'linhas': linhas,
        'filtros': {'competencia': competencia, 'convenio': convenio},
        'competencias': competencias,
        'totais': totais,
    }
    return render(request, 'faturamento_medico/listar_extrato_pagamento.html', context)


def importar_extrato_pagamento_bradesco(request):
    """Importa Demonstrativo de Pagamento TISS Bradesco Saúde (PDF)."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    def _parse_data_sessao(val):
        if not val:
            return None
        if isinstance(val, date):
            return val
        try:
            return date.fromisoformat(str(val)[:10])
        except (TypeError, ValueError):
            return None

    preview = None
    if request.method == 'POST':
        acao = request.POST.get('acao', 'preview')
        competencia = (request.POST.get('competencia') or '').strip()

        if acao == 'confirmar':
            dados_json = request.session.pop('extrato_pagamento_preview', None)
            if not dados_json:
                messages.error(request, 'Prévia expirada. Importe o PDF novamente.')
                return redirect('faturamento_medico:importar_extrato_pagamento_bradesco')
            competencia_sessao = (dados_json.get('competencia') or competencia or '').strip()
            if not competencia_sessao:
                messages.error(request, 'Competência não informada. Refaça a importação informando MM/AAAA.')
                return redirect('faturamento_medico:importar_extrato_pagamento_bradesco')
            criados = 0
            ignorados = 0
            for row in dados_json.get('linhas', []):
                try:
                    ExtratoPagamentoConvenio.objects.create(
                        empresa_id=empresa_id,
                        competencia=competencia_sessao,
                        convenio=row.get('convenio') or 'BRADESCO SAUDE',
                        data_lote=_parse_data_sessao(row.get('data_lote')),
                        lote=row.get('lote') or '',
                        protocolo=row.get('protocolo') or '',
                        qt_guias=row.get('qt_guias'),
                        valor=Decimal(str(row.get('valor') or 0)),
                        valor_processado=Decimal(str(row.get('valor_processado') or 0)),
                        valor_glosado=Decimal(str(row.get('valor_glosado') or 0)),
                        valor_liberado=Decimal(str(row.get('valor_liberado') or 0)),
                        retencoes=Decimal(str(row.get('retencoes') or 0)),
                        liquido=Decimal(str(row.get('liquido') or 0)),
                        data_previsao=_parse_data_sessao(row.get('data_previsao')),
                        numero_demonstrativo=row.get('numero_demonstrativo') or '',
                        nome_arquivo=dados_json.get('nome_arquivo') or '',
                    )
                    criados += 1
                except Exception:
                    ignorados += 1
            messages.success(
                request,
                f'Importação concluída: {criados} protocolo(s) gravado(s) na competência {competencia_sessao}'
                + (f', {ignorados} duplicado(s) ignorado(s).' if ignorados else '.'),
            )
            return redirect('faturamento_medico:listar_extrato_pagamento')

        arquivo = request.FILES.get('arquivo')
        if not arquivo:
            messages.error(request, 'Selecione o PDF do demonstrativo.')
            return redirect('faturamento_medico:importar_extrato_pagamento_bradesco')

        try:
            from .bradesco_tiss_pdf import parse_extrato_pagamento_bradesco, _parse_competencia

            parsed = parse_extrato_pagamento_bradesco(
                arquivo,
                competencia=competencia,
                nome_arquivo=arquivo.name,
            )
            competencia_final = (
                _parse_competencia(competencia)
                or parsed['cabecalho'].get('competencia')
                or _parse_competencia(arquivo.name)
                or ''
            )
            linhas_sessao = []
            for row in parsed['linhas']:
                row_copy = dict(row)
                row_copy['competencia'] = competencia_final
                linhas_sessao.append({
                    k: (
                        v.isoformat() if hasattr(v, 'isoformat')
                        else float(v) if isinstance(v, Decimal)
                        else v
                    )
                    for k, v in row_copy.items()
                })
            cab_serializado = {
                k: (v.isoformat() if hasattr(v, 'isoformat') else v)
                for k, v in parsed['cabecalho'].items()
            }
            request.session['extrato_pagamento_preview'] = {
                'cabecalho': cab_serializado,
                'linhas': linhas_sessao,
                'nome_arquivo': arquivo.name,
                'competencia': competencia_final,
            }
            linhas_preview = []
            for row in parsed['linhas']:
                r = dict(row)
                r['competencia'] = competencia_final
                linhas_preview.append(r)
            preview = {
                'cabecalho': parsed['cabecalho'],
                'linhas': linhas_preview,
                'nome_arquivo': arquivo.name,
                'competencia': competencia_final,
                'qtd_protocolos': len(parsed['linhas']),
            }
        except Exception as e:
            logger.exception('Erro ao importar extrato pagamento Bradesco')
            messages.error(request, f'Erro ao ler PDF: {e}')
            return redirect('faturamento_medico:importar_extrato_pagamento_bradesco')

    context = {
        'titulo': 'Importar Extrato de Pagamento — Bradesco Saúde',
        'preview': preview,
        'competencia_padrao': (request.POST.get('competencia') or request.GET.get('competencia') or '').strip(),
    }
    return render(request, 'faturamento_medico/importar_extrato_pagamento.html', context)


def baixar_extrato_pagamento(request, pk):
    """Baixa manual — concilia recebimento com extrato bancário."""
    from extrato.models import Banco

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    extrato = get_object_or_404(ExtratoPagamentoConvenio, pk=pk, empresa_id=empresa_id)
    bancos = Banco.objects.order_by('nome')

    if request.method == 'POST':
        data_receb = request.POST.get('data_recebimento')
        valor_raw = (request.POST.get('valor_recebido') or '').strip()
        banco = (request.POST.get('banco') or '').strip()

        if not data_receb or not valor_raw or not banco:
            messages.error(request, 'Informe data de recebimento, valor recebido e banco.')
            return redirect('faturamento_medico:baixar_extrato_pagamento', pk=pk)

        try:
            from emprestimos.sicoob_pdf import _dec
            extrato.data_recebimento = date.fromisoformat(data_receb)
            extrato.valor_recebido = _dec(valor_raw)
            extrato.banco = banco
            extrato.aplicar_status_recebimento(data_recebimento_default=extrato.data_recebimento)
            extrato.save(update_fields=[
                'data_recebimento', 'valor_recebido', 'banco', 'status_recebimento', 'data_atualizacao',
            ])
            extrato.sincronizar_baixado_lote()
            n_final = FaturamentoMedico.objects.filter(
                empresa_id=empresa_id,
                lote=str(extrato.lote_faturamento_id),
                status='finalizado',
            ).count() if extrato.lote_faturamento_id else 0
            msg = 'Baixa registrada com sucesso.'
            if n_final:
                msg += f' {n_final} faturamento(s) marcado(s) como Finalizado.'
            messages.success(request, msg)
            return redirect('faturamento_medico:listar_extrato_pagamento')
        except (ValueError, InvalidOperation):
            messages.error(request, 'Data ou valor inválido.')
            return redirect('faturamento_medico:baixar_extrato_pagamento', pk=pk)

    sugestao_valor = extrato.liquido or extrato.valor_liberado or Decimal('0')
    context = {
        'titulo': 'Baixar recebimento — Extrato convênio',
        'extrato': extrato,
        'bancos': bancos,
        'sugestao_valor': sugestao_valor,
        'data_hoje': timezone.now().date().isoformat(),
    }
    return render(request, 'faturamento_medico/baixar_extrato_pagamento.html', context)


def estornar_baixa_extrato_pagamento(request, pk):
    """Remove baixa para permitir nova conciliação."""
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    if request.method != 'POST':
        return redirect('faturamento_medico:listar_extrato_pagamento')

    extrato = get_object_or_404(ExtratoPagamentoConvenio, pk=pk, empresa_id=empresa_id)
    extrato.data_recebimento = None
    extrato.valor_recebido = Decimal('0')
    extrato.banco = ''
    extrato.status_recebimento = (
        ExtratoPagamentoConvenio.STATUS_RECEBIMENTO_PENDENTE_COM_NOTA
        if (extrato.nota or '').strip()
        else ExtratoPagamentoConvenio.STATUS_RECEBIMENTO_PENDENTE
    )
    extrato.save(update_fields=[
        'data_recebimento', 'valor_recebido', 'banco', 'status_recebimento', 'data_atualizacao',
    ])
    extrato.sincronizar_baixado_lote()
    messages.success(request, 'Baixa estornada. Faturamentos do lote voltaram para Aguardando pagamento.')
    return redirect('faturamento_medico:listar_extrato_pagamento')


def _redirect_listar_extrato_pagamento(request):
    from urllib.parse import urlencode

    params = {}
    competencia = (request.GET.get('competencia') or request.POST.get('competencia') or '').strip()
    convenio = (request.GET.get('convenio') or request.POST.get('convenio') or '').strip()
    if competencia:
        params['competencia'] = competencia
    if convenio:
        params['convenio'] = convenio
    url = reverse('faturamento_medico:listar_extrato_pagamento')
    if params:
        url += '?' + urlencode(params)
    return redirect(url)


def editar_extrato_pagamento(request, pk):
    """Edita protocolo, nota fiscal, previsão, recebimento e valores complementares do extrato."""
    from emprestimos.sicoob_pdf import _dec
    from extrato.models import Banco

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('faturamento_medico:ftlistar')

    extrato = get_object_or_404(ExtratoPagamentoConvenio, pk=pk, empresa_id=empresa_id)

    if request.method == 'POST':
        extrato.protocolo = (request.POST.get('protocolo') or '').strip()
        extrato.nota = (request.POST.get('nota') or '').strip()

        valor_nota_raw = (request.POST.get('valor_nota') or '').strip()
        if valor_nota_raw:
            extrato.valor_nota = _dec(valor_nota_raw)
        else:
            extrato.valor_nota = None

        extrato.retencoes = _dec(request.POST.get('retencoes'))
        extrato.liquido = _dec(request.POST.get('liquido'))
        extrato.valor_glosado = _dec(request.POST.get('valor_glosado'))
        if (extrato.valor or 0) > 0:
            extrato.valor_liberado = max(extrato.valor - extrato.valor_glosado, Decimal('0'))

        data_previsao_raw = (request.POST.get('data_previsao') or '').strip()
        if data_previsao_raw:
            try:
                extrato.data_previsao = date.fromisoformat(data_previsao_raw)
            except ValueError:
                messages.error(request, 'Data de previsão inválida.')
                return redirect('faturamento_medico:editar_extrato_pagamento', pk=pk)
        else:
            extrato.data_previsao = None

        extrato.banco = (request.POST.get('banco') or '').strip()
        valor_recebido_raw = (request.POST.get('valor_recebido') or '').strip()
        if valor_recebido_raw:
            extrato.valor_recebido = _dec(valor_recebido_raw)
        else:
            extrato.valor_recebido = Decimal('0')

        data_receb_raw = (request.POST.get('data_recebimento') or '').strip()
        if data_receb_raw:
            try:
                extrato.data_recebimento = date.fromisoformat(data_receb_raw)
            except ValueError:
                messages.error(request, 'Data de recebimento inválida.')
                return redirect('faturamento_medico:editar_extrato_pagamento', pk=pk)
        else:
            extrato.data_recebimento = None

        status_form = (request.POST.get('status_recebimento') or '').strip()
        extrato.aplicar_status_recebimento(
            status_form,
            data_recebimento_default=timezone.now().date(),
        )
        if extrato.status_recebimento != ExtratoPagamentoConvenio.STATUS_RECEBIMENTO_FINALIZADO:
            extrato.valor_recebido = Decimal('0')
            extrato.data_recebimento = None

        extrato.save()
        extrato.sincronizar_baixado_lote()
        messages.success(request, 'Extrato atualizado com sucesso.')
        return _redirect_listar_extrato_pagamento(request)

    sugestao_valor = extrato.valor_esperado_recebimento()
    context = {
        'titulo': 'Editar Extrato de Pagamento — Convênio',
        'extrato': extrato,
        'bancos': Banco.objects.order_by('nome'),
        'sugestao_valor': sugestao_valor,
        'status_recebimento_choices': ExtratoPagamentoConvenio.STATUS_RECEBIMENTO_CHOICES,
        'filtros': {
            'competencia': (request.GET.get('competencia') or '').strip(),
            'convenio': (request.GET.get('convenio') or '').strip(),
        },
    }
    return render(request, 'faturamento_medico/editar_extrato_pagamento.html', context)

