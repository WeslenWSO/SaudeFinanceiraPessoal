from datetime import datetime
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from categoria.models import Categoria
from empresa.models import Empresa
from fluxo_de_caixa.services.lancamentos_celula import (
    BLOCO_TIPO_CAP,
    listar_lancamentos_celula_fluxo,
)
from fluxo_de_caixa.services.montar_fluxo_mensal import MESES_NOME
from fluxo_de_caixa.services.comparar_receita_grid import (
    CMP_LABELS,
    anexar_comparativo_receita_grid,
)
from fluxo_de_caixa.services.comparar_receita_mes import montar_comparativo_receita
from fluxo_de_caixa.services.montar_fluxo_mensal import (
    FLAG_PCT_LIMITE,
    cabecalhos_meses,
    montar_dados_completos,
    montar_grafico_planilha,
    montar_linhas_planilha,
)


@login_required
def fluxo_caixa_mensal(request):
    ano = int(request.GET.get('ano', datetime.now().year))
    modo = request.GET.get('modo', 'planilha')
    cmp_receita = (request.GET.get('cmp_receita') or '').strip().lower()
    if cmp_receita not in ('car', 'fat'):
        cmp_receita = ''
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        from django.contrib import messages
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('dashboard:index')
    empresa = Empresa.objects.get(id=empresa_id)

    meses = list(range(1, 13))
    context = {
        'empresa': empresa,
        'meses': meses,
        'meses_cab': cabecalhos_meses(ano),
        'ano': ano,
        'anos_disponiveis': range(2020, datetime.now().year + 2),
        'flag_pct_limite': float(FLAG_PCT_LIMITE),
        'modo': modo,
        'cmp_receita': cmp_receita,
        'cmp_receita_label': CMP_LABELS.get(cmp_receita, ''),
    }

    if modo == 'completo':
        dados, grafico_torre = montar_dados_completos(empresa, ano)
        context['dados'] = dados
        context['grafico_torre'] = grafico_torre
    else:
        linhas = montar_linhas_planilha(empresa, ano)
        if cmp_receita:
            linhas = anexar_comparativo_receita_grid(linhas, empresa, ano, cmp_receita)
        context['linhas'] = linhas
        context['grafico_planilha'] = montar_grafico_planilha(linhas, ano)
        context['grafico_torre'] = {'tem_dados': False}

    return render(request, 'fluxo_de_caixa/fluxo_caixa_mensal.html', context)


@login_required
def lancamentos_celula(request):
    """Drill-down: lançamentos de uma célula (categoria + mês) do fluxo."""
    ano = int(request.GET.get('ano', datetime.now().year))
    mes = int(request.GET.get('mes', 0))
    categoria_id = int(request.GET.get('categoria_id') or 0)
    bloco = (request.GET.get('bloco') or '').strip().lower()

    if mes < 1 or mes > 12:
        raise Http404('Mês inválido')
    if not categoria_id or bloco not in (
        'receita', 'estorno', 'despesa', 'investimento', 'lucro', 'emprestimo',
    ):
        raise Http404('Parâmetros inválidos')

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('dashboard:index')

    empresa = Empresa.objects.get(id=empresa_id)
    try:
        categoria = Categoria.objects.get(id=categoria_id, empresa=empresa)
    except Categoria.DoesNotExist:
        raise Http404('Categoria não encontrada')

    if bloco == 'receita':
        if categoria.tipo != 'R':
            raise Http404('Categoria não é receita')
    elif bloco == 'estorno':
        if categoria.tipo != 'T':
            raise Http404('Categoria não é estorno de receita')
    elif categoria.tipo != BLOCO_TIPO_CAP.get(bloco):
        raise Http404('Categoria não pertence a este bloco')

    resultado = listar_lancamentos_celula_fluxo(empresa, ano, mes, categoria_id, bloco)
    di, df = resultado['data_inicio'], resultado['data_fim']
    categoria_label = f'{categoria.classificacao} {categoria.nome}'.strip()

    if bloco in ('receita', 'estorno'):
        legenda = 'recebido no mês'
        q = {
            'categoria': categoria_id,
            'data_inicio': '2000-01-01',
            'data_fim': df.isoformat(),
            'recebimento_inicio': di.isoformat(),
            'recebimento_fim': df.isoformat(),
            'status': 'pago',
            'per_page': '100',
        }
        link_externa = reverse('contasareceber:crlistar') + '?' + urlencode(q)
    else:
        legenda = 'pago no mês (data pagamento)'
        q = {
            'categoria': categoria_id,
            'filtro_data': 'pagamento',
            'data_inicio': di.isoformat(),
            'data_fim': df.isoformat(),
            'status': 'pago',
            'per_page': '100',
        }
        link_externa = reverse('contasapagar:listaAPagar') + '?' + urlencode(q)

    return render(
        request,
        'fluxo_de_caixa/lancamentos_celula.html',
        {
            'empresa': empresa,
            'ano': ano,
            'mes': mes,
            'mes_nome': MESES_NOME[mes - 1],
            'bloco': bloco,
            'categoria': categoria,
            'categoria_label': categoria_label,
            'resultado': resultado,
            'legenda_regime': legenda,
            'link_lista_externa': link_externa,
        },
    )


@login_required
def comparar_receita(request):
    """Comparativo anual: receita do fluxo × CAR (caixa) × faturamento médico."""
    ano = int(request.GET.get('ano', datetime.now().year))
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        from django.contrib import messages
        messages.error(request, 'Empresa não encontrada na sessão.')
        return redirect('dashboard:index')
    empresa = Empresa.objects.get(id=empresa_id)
    comparativo = montar_comparativo_receita(empresa, ano)
    return render(
        request,
        'fluxo_de_caixa/comparar_receita.html',
        {
            'empresa': empresa,
            'ano': ano,
            'anos_disponiveis': range(2020, datetime.now().year + 2),
            'comparativo': comparativo,
        },
    )


@login_required
def buscar_categorias(request):
    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return JsonResponse({'error': 'Empresa não encontrada na sessão.'}, status=400)

    try:
        empresa = Empresa.objects.get(id=empresa_id)
    except Empresa.DoesNotExist:
        return JsonResponse({'error': 'Empresa não encontrada.'}, status=404)

    termo = request.GET.get('q', '').strip()
    if len(termo) < 4:
        return JsonResponse({'categorias': []})

    categorias = Categoria.objects.filter(
        empresa=empresa
    ).filter(
        Q(nome__icontains=termo) | Q(classificacao__icontains=termo)
    ).order_by('tipo', 'nome')[:20]

    categorias_data = []
    for categoria in categorias:
        tipo_display = {
            'R': 'Receita',
            'D': 'Despesa',
            'I': 'Investimento',
            'L': 'Distribuição de Lucro',
            'E': 'Empréstimos',
        }.get(categoria.tipo, categoria.tipo)

        categorias_data.append({
            'id': categoria.id,
            'nome': categoria.nome,
            'classificacao': categoria.classificacao,
            'nome_completo': f'{categoria.classificacao} {categoria.nome}'.strip(),
            'tipo': categoria.tipo,
            'tipo_display': tipo_display,
            'grupo': categoria.grupo,
        })

    return JsonResponse({'categorias': categorias_data})
