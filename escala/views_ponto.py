"""Controle de ponto: importação (Excel/print), conferência, resumo do mês e espelho."""
from __future__ import annotations

import logging
import unicodedata
from datetime import date
from functools import wraps

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .models import FechamentoPonto, Funcionario, RegistroPonto
from .ponto import banco_ate, trabalha_domingo, calcular_dia, hm, ler_excel, ler_imagem, ler_texto, para_data, para_hora, para_minutos, resumo
from .views import MESES, _ano_mes

logger = logging.getLogger(__name__)
CODIGO_MENU_PONTO = 'ponto'
SESSAO = 'ponto_importacao'
DIAS_SEMANA_LONGO = ['Segunda', 'Terça', 'Quarta', 'Quinta', 'Sexta', 'Sábado', 'Domingo']


def ponto_required(view_func):
    @login_required
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        from usuario.menu import usuario_pode_menu

        if not usuario_pode_menu(request.user, CODIGO_MENU_PONTO):
            messages.error(request, 'Controle de ponto: sem permissão. Peça ao administrador para liberar no menu.')
            return redirect('escala:minha_escala')
        if not request.session.get('empresa_id'):
            messages.warning(request, 'Selecione uma empresa.')
            return redirect('dashboard:index')
        return view_func(request, *args, **kwargs)

    return _wrapped


def _norm(t) -> str:
    return unicodedata.normalize('NFKD', str(t or '')).encode('ascii', 'ignore').decode().upper().strip()


def _adivinhar_funcionario(nome: str, funcionarios) -> int | None:
    alvo = _norm(nome)
    if not alvo:
        return None
    for f in funcionarios:  # nome completo
        if _norm(f.nome) == alvo:
            return f.pk
    primeiro = alvo.split()[0]
    candidatos = [f for f in funcionarios if _norm(f.nome).split()[:1] == [primeiro]]
    return candidatos[0].pk if len(candidatos) == 1 else None


def _fmt_hora(t) -> str:
    return t.strftime('%H:%M') if t else ''


# ---------------------------------------------------------------- resumo do mês

@ponto_required
def ponto_resumo(request):
    empresa_id = request.session['empresa_id']
    ano, mes = _ano_mes(request)
    linhas = []
    fechamentos = {
        fc.funcionario_id: fc
        for fc in FechamentoPonto.objects.filter(funcionario__empresa_id=empresa_id, ano=ano, mes=mes)
    }
    for f in Funcionario.objects.filter(empresa_id=empresa_id, ativo=True).order_by('setor', 'nome'):
        regs = RegistroPonto.objects.filter(funcionario=f, data__year=ano, data__month=mes)
        banco = banco_ate(f, ano, mes)
        r = resumo(regs)
        fc = fechamentos.get(f.pk)
        linhas.append({
            'funcionario': f, 'tem': bool(r['dias'] or regs.exists()), **{k: hm(v) for k, v in r.items() if k != 'dias'},
            'dias': r['dias'], 'saldo_num': r['saldo'], 'saldo_fmt': hm(r['saldo'], sinal=True),
            'acumulado_num': banco['saldo'], 'acumulado_fmt': hm(banco['saldo'], sinal=True),
            'acumulado100': hm(banco['extra100']),
            'fechamento': fc, 'ajuste_fmt': hm(fc.ajuste_min, sinal=True) if fc else '',
        })
    ant = (ano - 1, 12) if mes == 1 else (ano, mes - 1)
    prox = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    return render(request, 'escala/ponto_resumo.html', {
        'linhas': linhas, 'ano': ano, 'mes': mes, 'mes_nome': MESES[mes],
        'ano_ant': ant[0], 'mes_ant': ant[1], 'ano_prox': prox[0], 'mes_prox': prox[1],
    })


# ---------------------------------------------------------------- importar

def _completar_previsto(linhas: list[dict], func, post) -> None:
    """Dias sem 'Jornada prevista' no texto: feriado = 0; senão escala cadastrada; senão jornada informada na tela."""
    escala = {d: j.minutos for d, j in func.jornada_por_dia().items()}
    informado = {i: para_minutos(post.get('prev_semana')) for i in range(5)}
    informado[5] = para_minutos(post.get('prev_sabado'))
    informado[6] = 0
    usar_escala = post.get('previsto_origem', 'escala') == 'escala'
    for l in linhas:
        if l['previsto'] is not None:
            continue
        wd = l['data'].weekday()
        if l['feriado']:
            prev = 0
        elif usar_escala and escala:
            prev = escala.get(wd, 0)
        else:
            prev = informado[wd]
        l['previsto'] = prev
        l.update(calcular_dia(l['marcacoes'], prev, l['feriado']))


@ponto_required
def ponto_importar(request):
    empresa_id = request.session['empresa_id']
    funcionarios = Funcionario.objects.filter(empresa_id=empresa_id, ativo=True).order_by('nome')
    if request.method == 'POST':
        arq = request.FILES.get('arquivo')
        texto = (request.POST.get('texto') or '').strip()
        if not arq and not texto:
            messages.error(request, 'Escolha o arquivo do ponto (Excel ou imagem) ou cole o texto.')
            return redirect('escala:ponto_importar')
        if texto and not request.POST.get('funcionario'):
            messages.error(request, 'Para texto colado, escolha o funcionário.')
            return render(request, 'escala/ponto_importar.html', {
                'funcionarios': funcionarios, 'post': request.POST, 'mes_modelo': date.today().strftime('%Y-%m')})
        nome_arq = arq.name.lower() if arq else 'texto colado'
        try:
            if not arq:
                dados, origem = ler_texto(texto), 'manual'
                _completar_previsto(dados['linhas'], funcionarios.get(pk=request.POST['funcionario']), request.POST)
            elif nome_arq.endswith(('.xlsx', '.xlsm')):
                dados, origem = ler_excel(arq), 'excel'
            elif nome_arq.endswith(('.png', '.jpg', '.jpeg', '.webp')):
                dados, origem = ler_imagem(arq.read()), 'imagem'
            else:
                messages.error(request, 'Formato não aceito. Use Excel (.xlsx) ou imagem (.png/.jpg).')
                return redirect('escala:ponto_importar')
        except Exception as exc:  # planilha fora do padrão, erro da IA etc.
            logger.exception('Falha ao ler ponto')
            messages.error(request, f'Não consegui ler o arquivo: {exc}')
            return redirect('escala:ponto_importar')
        if not dados['linhas']:
            messages.error(request, 'Nenhum dia encontrado no arquivo.')
            return redirect('escala:ponto_importar')

        func_id = request.POST.get('funcionario') or _adivinhar_funcionario(dados['nome'], funcionarios)
        func = funcionarios.filter(pk=func_id).first() if func_id else None
        domingo_folga = not trabalha_domingo(func)
        for l in dados['linhas']:
            if domingo_folga and l['data'].weekday() == 6 and l['previsto']:
                l['previsto'] = 0
        request.session[SESSAO] = {
            'nome': dados['nome'], 'origem': origem, 'arquivo': arq.name if arq else 'Texto colado',
            'funcionario': int(func_id) if func_id else None,
            'linhas': [{
                'data': l['data'].isoformat(), 'marcacoes': [_fmt_hora(m) for m in l['marcacoes']],
                'previsto': hm(l['previsto']), 'feriado': l['feriado'], 'observacao': l['observacao'],
            } for l in dados['linhas']],
        }
        return redirect('escala:ponto_conferir')
    return render(request, 'escala/ponto_importar.html', {
        'funcionarios': funcionarios, 'mes_modelo': date.today().strftime('%Y-%m')})


@ponto_required
def ponto_conferir(request):
    empresa_id = request.session['empresa_id']
    imp = request.session.get(SESSAO)
    if not imp:
        messages.info(request, 'Importe um arquivo primeiro.')
        return redirect('escala:ponto_importar')
    funcionarios = Funcionario.objects.filter(empresa_id=empresa_id, ativo=True).order_by('nome')

    if request.method == 'POST':
        func = Funcionario.objects.filter(pk=request.POST.get('funcionario'), empresa_id=empresa_id).first()
        meses = {(int(l['data'][:4]), int(l['data'][5:7])) for l in imp['linhas']}
        fechados = [
            f'{fc.mes:02d}/{fc.ano}' for fc in FechamentoPonto.objects.filter(funcionario=func)
            if (fc.ano, fc.mes) in meses
        ] if func else []
        if not func:
            messages.error(request, 'Escolha o funcionário deste ponto.')
        elif fechados:
            messages.error(request, f'O ponto de {func.nome} em {", ".join(fechados)} já foi fechado. '
                                    'Reabra o mês no espelho para importar de novo.')
        else:
            n = len(imp['linhas'])
            domingo_trabalha = trabalha_domingo(func)
            salvos = 0
            with transaction.atomic():
                for i in range(n):
                    dia = para_data(request.POST.get(f'data_{i}'))
                    if not dia:
                        continue
                    reg, _ = RegistroPonto.objects.get_or_create(funcionario=func, data=dia)
                    (reg.entrada, reg.saida_intervalo, reg.retorno_intervalo, reg.saida) = [
                        para_hora(request.POST.get(f'{c}_{i}')) for c in ('e', 'si', 'ri', 's')
                    ]
                    reg.previsto_min = para_minutos(request.POST.get(f'prev_{i}'))
                    if dia.weekday() == 6 and not domingo_trabalha:
                        reg.previsto_min = 0  # domingo = folga
                    reg.feriado = request.POST.get(f'fer_{i}') == 'on'
                    reg.observacao = (request.POST.get(f'obs_{i}') or '')[:200]
                    reg.origem = imp['origem']
                    reg.recalcular()
                    reg.save()
                    salvos += 1
            request.session.pop(SESSAO, None)
            primeiro = para_data(imp['linhas'][0]['data'])
            messages.success(request, f'Ponto de {func.nome}: {salvos} dia(s) salvos.')
            return redirect('escala:ponto_espelho', funcionario=func.pk, ano=primeiro.year, mes=primeiro.month)

    linhas = []
    for i, l in enumerate(imp['linhas']):
        dia = date.fromisoformat(l['data'])
        marc = [para_hora(m) for m in l['marcacoes']]
        calc = calcular_dia(marc, para_minutos(l['previsto']), l['feriado'])
        linhas.append({
            'i': i, 'data': dia, 'semana': DIAS_SEMANA_LONGO[dia.weekday()], 'marcacoes': l['marcacoes'],
            'previsto': l['previsto'], 'feriado': l['feriado'], 'observacao': l['observacao'],
            'trabalhado': hm(calc['trabalhado']), 'extra': hm(calc['extra']), 'falta': hm(calc['falta']),
            'extra100': hm(calc['extra100']), 'incompleta': calc['incompleta'],
        })
    existentes = 0
    if imp.get('funcionario'):
        datas = [date.fromisoformat(l['data']) for l in imp['linhas']]
        existentes = RegistroPonto.objects.filter(funcionario_id=imp['funcionario'], data__in=datas).count()
    return render(request, 'escala/ponto_conferir.html', {
        'imp': imp, 'linhas': linhas, 'funcionarios': funcionarios, 'existentes': existentes,
    })


@ponto_required
def ponto_cancelar(request):
    request.session.pop(SESSAO, None)
    return redirect('escala:ponto_resumo')


# ---------------------------------------------------------------- espelho

@ponto_required
def ponto_espelho(request, funcionario, ano, mes):
    func = get_object_or_404(Funcionario, pk=funcionario, empresa_id=request.session['empresa_id'])
    regs = list(RegistroPonto.objects.filter(funcionario=func, data__year=ano, data__month=mes).order_by('data'))
    r = resumo(regs)
    acumulado = banco_ate(func, ano, mes)['saldo']
    fechamento = FechamentoPonto.objects.filter(funcionario=func, ano=ano, mes=mes).first()
    # saldo que vem de antes do mês (meses anteriores, fechamentos e saldo de implantação)
    ref = func.banco_inicial_ref
    if ref and date(ano, mes, 1) < ref:
        saldo_anterior, correr = 0, False  # mês anterior à implantação: não entra no banco
    else:
        saldo_anterior = banco_ate(func, ano, mes, incluir_fechamento_do_mes=False)['saldo'] - r['saldo']
        correr = True
    linhas, corrente, no_mes = [], saldo_anterior, 0
    for x in regs:
        corrente += x.extra_min - x.falta_min
        no_mes += x.extra_min - x.falta_min
        linhas.append({
            'reg': x, 'semana': DIAS_SEMANA_LONGO[x.data.weekday()],
            'incompleta': calcular_dia(x.marcacoes, x.previsto_min, x.feriado)['incompleta'],
            'trabalhado': hm(x.trabalhado_min), 'previsto': hm(x.previsto_min), 'extra': hm(x.extra_min),
            'falta': hm(x.falta_min), 'extra100': hm(x.extra100_min),
            'mes_acum': no_mes, 'mes_acum_fmt': hm(no_mes, sinal=True),
            'acum': corrente, 'acum_fmt': hm(corrente, sinal=True) if correr else '—',
        })
    ant = (ano - 1, 12) if mes == 1 else (ano, mes - 1)
    prox = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    return render(request, 'escala/ponto_espelho.html', {
        'func': func, 'linhas': linhas, 'tot': {k: hm(v) for k, v in r.items() if k != 'dias'},
        'dias': r['dias'], 'saldo': r['saldo'], 'saldo_fmt': hm(r['saldo'], sinal=True),
        'acumulado': acumulado, 'acumulado_fmt': hm(acumulado, sinal=True),
        'fechamento': fechamento,
        'saldo_anterior': saldo_anterior, 'saldo_anterior_fmt': hm(saldo_anterior, sinal=True),
        'fech_ajuste': hm(fechamento.ajuste_min, sinal=True) if fechamento else '',
        'fech_ajuste100': hm(fechamento.ajuste100_min) if fechamento else '',
        'ano': ano, 'mes': mes, 'mes_nome': MESES[mes],
        'ano_ant': ant[0], 'mes_ant': ant[1], 'ano_prox': prox[0], 'mes_prox': prox[1],
    })


# ---------------------------------------------------------------- fechamento do mês

def _previa_fechamento(func, ano: int, mes: int) -> dict:
    regs = RegistroPonto.objects.filter(funcionario=func, data__year=ano, data__month=mes)
    saldo_mes = resumo(regs)['saldo']
    banco = banco_ate(func, ano, mes, incluir_fechamento_do_mes=False)
    total = banco['saldo']  # inclui o saldo de implantação, se houver
    return {
        'anterior': total - saldo_mes, 'saldo_mes': saldo_mes, 'total': total,
        'extra100_mes': sum(r.extra100_min for r in regs),
        'extra100': banco['extra100'],
        'tem_ponto': regs.exists(),
    }


@ponto_required
def ponto_fechar(request, funcionario, ano, mes):
    func = get_object_or_404(Funcionario, pk=funcionario, empresa_id=request.session['empresa_id'])
    voltar = redirect('escala:ponto_espelho', funcionario=func.pk, ano=ano, mes=mes)
    if FechamentoPonto.objects.filter(funcionario=func, ano=ano, mes=mes).exists():
        messages.info(request, 'Este mês já está fechado.')
        return voltar
    ref = func.banco_inicial_ref
    if ref and date(ano, mes, 1) < ref:
        messages.error(request, f'Este mês é anterior ao saldo de implantação ({ref:%m/%Y}); não entra no banco.')
        return voltar
    p = _previa_fechamento(func, ano, mes)

    if request.method == 'POST':
        acao = request.POST.get('acao')
        if acao not in (FechamentoPonto.PAGAR, FechamentoPonto.MANTER):
            messages.error(request, 'Escolha: pagar e zerar, ou manter no banco.')
        else:
            pagar100 = request.POST.get('pagar_extra100') == 'on'
            fc = FechamentoPonto.objects.create(
                funcionario=func, ano=ano, mes=mes, acao=acao,
                saldo_anterior_min=p['anterior'], saldo_mes_min=p['saldo_mes'],
                ajuste_min=p['total'] if acao == FechamentoPonto.PAGAR else 0,
                extra100_mes_min=p['extra100_mes'], ajuste100_min=p['extra100'] if pagar100 else 0,
                observacao=(request.POST.get('observacao') or '')[:200], fechado_por=request.user,
            )
            if acao == FechamentoPonto.PAGAR:
                txt = 'pagas' if fc.ajuste_min >= 0 else 'descontadas'
                messages.success(request, f'Mês fechado: {hm(abs(fc.ajuste_min))} {txt}. '
                                          'O banco começa o próximo mês zerado.')
            else:
                messages.success(request, f'Mês fechado: saldo de {hm(p["total"], sinal=True)} '
                                          'mantido no banco para compensar em folga.')
            return voltar

    return render(request, 'escala/ponto_fechar.html', {
        'func': func, 'ano': ano, 'mes': mes, 'mes_nome': MESES[mes], 'p': p,
        'anterior_fmt': hm(p['anterior'], sinal=True), 'saldo_mes_fmt': hm(p['saldo_mes'], sinal=True),
        'total_fmt': hm(p['total'], sinal=True), 'total_abs': hm(abs(p['total'])),
        'extra100_fmt': hm(p['extra100']),
    })


@require_POST
@ponto_required
def ponto_reabrir(request, funcionario, ano, mes):
    func = get_object_or_404(Funcionario, pk=funcionario, empresa_id=request.session['empresa_id'])
    posterior = FechamentoPonto.objects.filter(funcionario=func).filter(
        Q(ano__gt=ano) | Q(ano=ano, mes__gt=mes)).exists()
    if posterior:
        messages.error(request, 'Há um mês posterior já fechado. Reabra primeiro o mês mais recente.')
    else:
        FechamentoPonto.objects.filter(funcionario=func, ano=ano, mes=mes).delete()
        messages.success(request, f'Mês {mes:02d}/{ano} reaberto: o saldo voltou para o banco de horas.')
    return redirect('escala:ponto_espelho', funcionario=func.pk, ano=ano, mes=mes)


@ponto_required
def ponto_modelo(request):
    """Baixa a planilha modelo do mês (com os dias e a jornada prevista da escala, se houver)."""
    from django.http import HttpResponse

    from .ponto import gerar_modelo

    ano, mes = _ano_mes(request)
    func = Funcionario.objects.filter(
        pk=request.GET.get('funcionario') or 0, empresa_id=request.session['empresa_id']).first()
    previsto = {d: j.minutos for d, j in func.jornada_por_dia().items()} if func else {}
    conteudo = gerar_modelo(func.nome if func else '', ano, mes, previsto)
    nome = f'ponto_{(func.nome if func else "modelo").replace(" ", "_")}_{mes:02d}-{ano}.xlsx'
    resp = HttpResponse(conteudo, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    resp['Content-Disposition'] = f'attachment; filename="{nome}"'
    return resp


# ---------------------------------------------------------------- saldo de implantação

@ponto_required
def ponto_saldo_inicial(request):
    """Lança o saldo que cada funcionário já tinha no banco de horas antes de usar o sistema."""
    from .ponto import para_minutos_sinal

    empresa_id = request.session['empresa_id']
    funcionarios = list(Funcionario.objects.filter(empresa_id=empresa_id, ativo=True).order_by('setor', 'nome'))
    com_fechamento = set(FechamentoPonto.objects.filter(
        funcionario__empresa_id=empresa_id).values_list('funcionario_id', flat=True))

    if request.method == 'POST':
        alterados, erros = 0, []
        for f in funcionarios:
            if f.pk in com_fechamento:
                continue
            ref_txt = (request.POST.get(f'ref_{f.pk}') or '').strip()
            saldo_txt = request.POST.get(f'saldo_{f.pk}') or ''
            e100_txt = request.POST.get(f'e100_{f.pk}') or ''
            if ref_txt:
                try:
                    a, m = ref_txt.split('-')[:2]
                    ref = date(int(a), int(m), 1)
                except ValueError:
                    erros.append(f.nome)
                    continue
                novo = (ref, para_minutos_sinal(saldo_txt), para_minutos(e100_txt))
            elif saldo_txt.strip() or e100_txt.strip():
                erros.append(f.nome)
                continue
            else:
                novo = (None, 0, 0)
            if novo != (f.banco_inicial_ref, f.banco_inicial_min, f.banco_inicial_100_min):
                f.banco_inicial_ref, f.banco_inicial_min, f.banco_inicial_100_min = novo
                f.save(update_fields=['banco_inicial_ref', 'banco_inicial_min', 'banco_inicial_100_min'])
                alterados += 1
        if erros:
            messages.error(request, 'Informe o mês de início para: ' + ', '.join(erros) + '.')
        if alterados or not erros:
            messages.success(request, f'Saldo de implantação salvo ({alterados} funcionário(s) alterado(s)).')
        return redirect('escala:ponto_saldo_inicial')

    linhas = [{
        'f': f, 'bloqueado': f.pk in com_fechamento,
        'ref': f.banco_inicial_ref.strftime('%Y-%m') if f.banco_inicial_ref else '',
        'saldo': hm(f.banco_inicial_min, sinal=True) if f.banco_inicial_ref else '',
        'e100': hm(f.banco_inicial_100_min) if f.banco_inicial_100_min else '',
    } for f in funcionarios]
    return render(request, 'escala/ponto_saldo_inicial.html', {'linhas': linhas})


# ---------------------------------------------------------------- corrigir um dia

@ponto_required
def ponto_dia(request, funcionario, data):
    """Corrige as batidas, a jornada prevista, o feriado e a observação de um dia."""
    func = get_object_or_404(Funcionario, pk=funcionario, empresa_id=request.session['empresa_id'])
    dia = para_data(data)
    if not dia:
        messages.error(request, 'Data inválida.')
        return redirect('escala:ponto_resumo')
    voltar = redirect('escala:ponto_espelho', funcionario=func.pk, ano=dia.year, mes=dia.month)
    if FechamentoPonto.objects.filter(funcionario=func, ano=dia.year, mes=dia.month).exists():
        messages.error(request, 'Este mês está fechado. Reabra o mês para corrigir.')
        return voltar
    reg = RegistroPonto.objects.filter(funcionario=func, data=dia).first() or RegistroPonto(funcionario=func, data=dia)

    if request.method == 'POST':
        (reg.entrada, reg.saida_intervalo, reg.retorno_intervalo, reg.saida) = [
            para_hora(request.POST.get(c)) for c in ('e', 'si', 'ri', 's')]
        reg.previsto_min = para_minutos(request.POST.get('prev'))
        if dia.weekday() == 6 and not trabalha_domingo(func):
            reg.previsto_min = 0
        reg.feriado = request.POST.get('feriado') == 'on'
        reg.observacao = (request.POST.get('obs') or '')[:200]
        reg.origem = 'manual'
        reg.recalcular()
        reg.save()
        messages.success(request, f'{dia:%d/%m/%Y} corrigido: trabalhado {hm(reg.trabalhado_min)}, '
                                  f'saldo do dia {hm(reg.extra_min - reg.falta_min, sinal=True)}.')
        return voltar

    return render(request, 'escala/ponto_dia.html', {
        'func': func, 'dia': dia, 'reg': reg, 'semana': DIAS_SEMANA_LONGO[dia.weekday()],
        'marc': [_fmt_hora(m) for m in reg.marcacoes], 'prev': hm(reg.previsto_min),
        'domingo_folga': dia.weekday() == 6 and not trabalha_domingo(func),
    })
