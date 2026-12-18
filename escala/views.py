"""Escala de funcionários: jornada semanal (gestor) e «Minha escala» (funcionário)."""
from __future__ import annotations

import calendar
from datetime import date
from functools import wraps
from itertools import groupby
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render

from usuario.auth_user import usuario_login_canonico

from .forms import FuncionarioForm, JornadaDiaForm
from .models import DIAS_SEMANA, Funcionario, JornadaDia, formatar_minutos
from .permissoes import usuario_gestor_escala

ROTULOS_MARCACAO = ['Entrada', 'Saída intervalo', 'Retorno', 'Saída']
DIAS_CURTOS = ['Seg', 'Ter', 'Qua', 'Qui', 'Sex', 'Sáb', 'Dom']
MESES = [
    '', 'Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho',
    'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro',
]


def gestor_required(view_func):
    @login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not usuario_gestor_escala(request.user):
            messages.error(request, 'Escala: sem permissão. Peça ao administrador para liberar «Escala de funcionários».')
            return redirect('escala:minha_escala')
        if not request.session.get('empresa_id'):
            messages.warning(request, 'Selecione uma empresa para montar a escala.')
            return redirect('dashboard:index')
        return view_func(request, *args, **kwargs)

    return _wrapped


def montar_quadro(funcionario: Funcionario) -> dict:
    """Linhas no formato do Excel: 4 marcações + linha de total, colunas Seg..Dom."""
    jornada = funcionario.jornada_por_dia()
    dias = [jornada.get(d) for d, _ in DIAS_SEMANA]
    linhas = [
        {'rotulo': rot, 'valores': [j.marcacoes[i] if j else None for j in dias]}
        for i, rot in enumerate(ROTULOS_MARCACAO)
    ]
    totais = [j.total if j else '' for j in dias]
    locais = [j.local if j else '' for j in dias]
    minutos = sum(j.minutos for j in dias if j)
    return {
        'funcionario': funcionario, 'linhas': linhas, 'totais': totais, 'locais': locais,
        'tem_local': any(locais),
        'total_semana': formatar_minutos(minutos),
    }


@gestor_required
def escala_semanal(request):
    """Quadro geral, agrupado por setor (igual à planilha)."""
    empresa_id = request.session['empresa_id']
    mostrar_inativos = request.GET.get('inativos') == '1'
    qs = Funcionario.objects.filter(empresa_id=empresa_id).prefetch_related('jornadas').select_related('usuario')
    if not mostrar_inativos:
        qs = qs.filter(ativo=True)
    setores = [
        {'setor': setor or 'SEM SETOR', 'quadros': [montar_quadro(f) for f in funcs]}
        for setor, funcs in groupby(qs.order_by('setor', 'nome'), key=lambda f: f.setor)
    ]
    return render(request, 'escala/escala_semanal.html', {
        'setores': setores, 'dias_curtos': DIAS_CURTOS, 'mostrar_inativos': mostrar_inativos,
    })


@gestor_required
def funcionario_form(request, pk=None):
    """Cadastro do funcionário + horários da semana na mesma tela."""
    empresa_id = request.session['empresa_id']
    obj = get_object_or_404(Funcionario, pk=pk, empresa_id=empresa_id) if pk else None
    jornada = obj.jornada_por_dia() if obj else {}

    form = FuncionarioForm(request.POST or None, instance=obj)
    dias_forms = []
    for dia, nome in DIAS_SEMANA:
        j = jornada.get(dia)
        inicial = {
            'local': j.local, 'entrada': j.entrada, 'saida_intervalo': j.saida_intervalo,
            'retorno_intervalo': j.retorno_intervalo, 'saida': j.saida,
        } if j else None
        dias_forms.append({
            'dia': dia, 'nome': nome,
            'form': JornadaDiaForm(request.POST or None, prefix=f'd{dia}', initial=inicial),
        })

    if request.method == 'POST':
        validos = form.is_valid() & all([d['form'].is_valid() for d in dias_forms])
        if validos:
            with transaction.atomic():
                func = form.save(commit=False)
                func.empresa_id = empresa_id
                func.save()
                for d in dias_forms:
                    dados = d['form'].cleaned_data
                    if dados.get('entrada') or dados.get('local'):
                        JornadaDia.objects.update_or_create(
                            funcionario=func, dia_semana=d['dia'], defaults=dados,
                        )
                    else:
                        JornadaDia.objects.filter(funcionario=func, dia_semana=d['dia']).delete()
            messages.success(request, f'Escala de «{func.nome}» salva.')
            return redirect('escala:semanal')
        messages.error(request, 'Corrija os campos destacados.')

    locais_usados = (
        JornadaDia.objects.filter(funcionario__empresa_id=empresa_id).exclude(local='')
        .values_list('local', flat=True).distinct().order_by('local')
    )
    return render(request, 'escala/funcionario_form.html', {
        'form': form, 'object': obj, 'dias_forms': dias_forms, 'rotulos': ROTULOS_MARCACAO,
        'locais_usados': locais_usados,
        'campos': ['entrada', 'saida_intervalo', 'retorno_intervalo', 'saida'],
    })


@login_required
def minha_escala(request):
    """O funcionário vê apenas a própria escala (vínculo pelo usuário de login)."""
    hoje = date.today()
    try:
        ano = int(request.GET.get('ano', hoje.year))
        mes = int(request.GET.get('mes', hoje.month))
        date(ano, mes, 1)
    except (TypeError, ValueError):
        ano, mes = hoje.year, hoje.month

    user = usuario_login_canonico(request.user) or request.user
    funcionarios = list(
        Funcionario.objects.filter(usuario=user, ativo=True).select_related('empresa').prefetch_related('jornadas')
    )

    quadros = []
    for f in funcionarios:
        jornada = f.jornada_por_dia()
        semanas = [
            [{'data': dt, 'do_mes': dt.month == mes, 'hoje': dt == hoje, 'jornada': jornada.get(dt.weekday())}
             for dt in semana]
            for semana in calendar.Calendar(firstweekday=0).monthdatescalendar(ano, mes)
        ]
        quadros.append({'quadro': montar_quadro(f), 'semanas': semanas})

    ant = (ano - 1, 12) if mes == 1 else (ano, mes - 1)
    prox = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    return render(request, 'escala/minha_escala.html', {
        'quadros': quadros, 'dias_curtos': DIAS_CURTOS, 'gestor': usuario_gestor_escala(request.user),
        'ano': ano, 'mes': mes, 'mes_nome': MESES[mes],
        'ano_ant': ant[0], 'mes_ant': ant[1], 'ano_prox': prox[0], 'mes_prox': prox[1],
    })


def _ano_mes(request) -> tuple[int, int]:
    hoje = date.today()
    try:
        ano = int(request.GET.get('ano', hoje.year))
        mes = int(request.GET.get('mes', hoje.month))
        date(ano, mes, 1)
    except (TypeError, ValueError):
        ano, mes = hoje.year, hoje.month
    return ano, mes


@gestor_required
def escala_mensal(request):
    """Administrador: calendário do mês com todos os funcionários (filtro por setor/funcionário)."""
    empresa_id = request.session['empresa_id']
    ano, mes = _ano_mes(request)
    hoje = date.today()
    setor = (request.GET.get('setor') or '').strip()
    func_id = (request.GET.get('funcionario') or '').strip()

    base = Funcionario.objects.filter(empresa_id=empresa_id, ativo=True)
    setores = list(base.exclude(setor='').values_list('setor', flat=True).distinct().order_by('setor'))
    todos = list(base.order_by('nome'))

    qs = base.prefetch_related('jornadas').order_by('setor', 'nome')
    if setor:
        qs = qs.filter(setor=setor)
    if func_id.isdigit():
        qs = qs.filter(pk=int(func_id))
    funcionarios = [(f, f.jornada_por_dia()) for f in qs]

    semanas = []
    for semana in calendar.Calendar(firstweekday=0).monthdatescalendar(ano, mes):
        linha = []
        for dt in semana:
            itens = []
            if dt.month == mes:
                for f, jornada in funcionarios:
                    j = jornada.get(dt.weekday())
                    if j:
                        itens.append({'funcionario': f, 'jornada': j})
            linha.append({'data': dt, 'do_mes': dt.month == mes, 'hoje': dt == hoje, 'itens': itens})
        semanas.append(linha)

    params = {}
    if setor:
        params['setor'] = setor
    if func_id.isdigit():
        params['funcionario'] = func_id
    filtros = '&' + urlencode(params) if params else ''
    ant = (ano - 1, 12) if mes == 1 else (ano, mes - 1)
    prox = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    return render(request, 'escala/escala_mensal.html', {
        'semanas': semanas, 'dias_curtos': DIAS_CURTOS, 'setores': setores, 'todos': todos,
        'setor': setor, 'func_id': func_id, 'um_funcionario': len(funcionarios) == 1,
        'filtros': filtros, 'ano': ano, 'mes': mes, 'mes_nome': MESES[mes],
        'ano_ant': ant[0], 'mes_ant': ant[1], 'ano_prox': prox[0], 'mes_prox': prox[1],
    })
