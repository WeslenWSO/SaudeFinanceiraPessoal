from datetime import date, datetime
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db.models import Q
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from categoria.models import Categoria
from empresa.models import Empresa
from fluxo_de_caixa.services.lancamentos_celula import (
    BLOCO_TIPO_CAP,
    aplicar_categoria_lancamentos_celula,
    cancelar_caps_selecionadas_fluxo,
    excluir_lancamentos_receita_fluxo,
    remover_caps_da_despesa_fluxo,
    listar_lancamentos_celula_fluxo,
    tipo_categoria_para_bloco,
)
from fluxo_de_caixa.services.montar_fluxo_mensal import MESES_NOME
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
    }

    if modo == 'completo':
        dados, grafico_torre = montar_dados_completos(empresa, ano)
        context['dados'] = dados
        context['grafico_torre'] = grafico_torre
    else:
        linhas = montar_linhas_planilha(empresa, ano)
        context['linhas'] = linhas
        context['grafico_planilha'] = montar_grafico_planilha(linhas, ano)
        context['grafico_torre'] = {'tem_dados': False}

    return render(request, 'fluxo_de_caixa/fluxo_caixa_mensal.html', context)


def _parse_iso_date(raw: str) -> date | None:
    text = (raw or '').strip()[:10]
    if not text:
        return None
    try:
        return datetime.strptime(text, '%Y-%m-%d').date()
    except ValueError:
        return None


def _url_lancamentos_celula(
    ano: int,
    mes: int,
    categoria_id: int,
    bloco: str,
    *,
    periodo_inicio: date | None = None,
    periodo_fim: date | None = None,
    busca_descricao: str = '',
) -> str:
    q = {
        'ano': ano,
        'mes': mes,
        'categoria_id': categoria_id,
        'bloco': bloco,
    }
    if periodo_inicio and periodo_fim:
        q['data_inicio'] = periodo_inicio.isoformat()
        q['data_fim'] = periodo_fim.isoformat()
    texto = (busca_descricao or '').strip()
    if texto:
        q['busca'] = texto
    return reverse('fluxo_de_caixa:lancamentos_celula') + '?' + urlencode(q)


def _periodo_lancamentos_celula(params) -> tuple[date | None, date | None, bool]:
    """Retorna (início, fim, período personalizado por datas)."""
    di = _parse_iso_date(params.get('data_inicio', ''))
    df = _parse_iso_date(params.get('data_fim', ''))
    if di and df:
        if di > df:
            di, df = df, di
        return di, df, True
    return None, None, False


@login_required
@require_http_methods(['GET', 'POST'])
def lancamentos_celula(request):
    """Drill-down: lançamentos de uma célula (categoria + mês) do fluxo."""
    params = request.GET if request.method == 'GET' else request.POST
    ano = int(params.get('ano', datetime.now().year))
    mes = int(params.get('mes', 0))
    categoria_id = int(params.get('categoria_id') or 0)
    bloco = (params.get('bloco') or '').strip().lower()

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

    busca_descricao = (params.get('busca') or '').strip()
    periodo_inicio, periodo_fim, periodo_personalizado = _periodo_lancamentos_celula(params)
    voltar_url = _url_lancamentos_celula(
        ano, mes, categoria_id, bloco,
        periodo_inicio=periodo_inicio,
        periodo_fim=periodo_fim,
        busca_descricao=busca_descricao,
    )

    if request.method == 'POST':
        acao = (request.POST.get('acao') or 'categoria').strip()
        selecionados = request.POST.getlist('selecionados')

        if acao == 'remover_despesa':
            n, msgs = remover_caps_da_despesa_fluxo(empresa, bloco, selecionados)
            if n:
                messages.success(
                    request,
                    f'{n} título(s) removido(s) da despesa (não entram mais no fluxo).',
                )
            else:
                messages.warning(request, ' '.join(msgs[:5]) if msgs else 'Nada alterado.')
            return redirect(voltar_url)

        if acao == 'excluir_receita':
            di_eff = periodo_inicio or date(ano, mes, 1)
            if periodo_fim:
                df_eff = periodo_fim
            else:
                from calendar import monthrange

                df_eff = date(ano, mes, monthrange(ano, mes)[1])
            n, msgs = excluir_lancamentos_receita_fluxo(
                empresa,
                bloco,
                selecionados,
                periodo_inicio=di_eff,
                periodo_fim=df_eff,
            )
            if n:
                messages.success(
                    request,
                    f'{n} lançamento(s) de receita removido(s) do fluxo.',
                )
            else:
                messages.warning(request, ' '.join(msgs[:5]) if msgs else 'Nada removido.')
            return redirect(voltar_url)

        if acao == 'cancelar_ca':
            forcar = request.POST.get('forcar_cancelar') == '1'
            n, msgs = cancelar_caps_selecionadas_fluxo(
                empresa, bloco, selecionados, forcar_local=forcar,
            )
            if n:
                messages.success(
                    request,
                    f'{n} título(s) cancelado(s) no sistema e removido(s) do fluxo.',
                )
            else:
                texto = ' '.join(msgs[:5]) if msgs else 'Nenhum título foi cancelado.'
                messages.warning(request, texto)
            return redirect(voltar_url)

        if acao == 'importar_faltantes_ca' and bloco == 'receita':
            from calendar import monthrange

            from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
            from dashboard.conta_azul.conferencia_receitas import sincronizar_receitas_faltantes_categoria

            di_eff = periodo_inicio or date(ano, mes, 1)
            df_eff = periodo_fim or date(ano, mes, monthrange(ano, mes)[1])
            try:
                client = ContaAzulClient.para_empresa(empresa)
                resultado_sync = sincronizar_receitas_faltantes_categoria(
                    empresa, client, di_eff, df_eff, categoria,
                )
            except ContaAzulAPIError as exc:
                messages.error(request, str(exc))
                return redirect(voltar_url)
            depois = resultado_sync['depois']
            antes = resultado_sync['antes']
            err = (resultado_sync.get('import_parcelas') or {}).get('erro')
            if err:
                messages.error(request, err)
            elif depois['n_faltantes'] == 0:
                messages.success(
                    request,
                    f'Conferido com o Conta Azul: {depois["n_faltantes"]} faltante(s). '
                    f'CA R$ {depois["total_ca"]:.2f} = SF R$ {depois["total_sf"]:.2f}. '
                    f'(Antes: diferença R$ {antes["diferenca"]:.2f}, '
                    f'{antes["n_faltantes"]} título(s).)',
                )
            else:
                messages.warning(
                    request,
                    f'Importados {len(resultado_sync.get("pids") or [])} título(s); '
                    f'ainda faltam {depois["n_faltantes"]} (dif. R$ {depois["diferenca"]:.2f}). '
                    f'CA R$ {depois["total_ca"]:.2f} × SF R$ {depois["total_sf"]:.2f}.',
                )
            sep = '&' if '?' in voltar_url else '?'
            return redirect(f'{voltar_url}{sep}conferir_ca=1')

        try:
            nova_categoria_id = int(request.POST.get('nova_categoria_id') or 0)
        except (TypeError, ValueError):
            nova_categoria_id = 0
        n, erro = aplicar_categoria_lancamentos_celula(
            empresa, bloco, selecionados, nova_categoria_id,
        )
        if erro:
            messages.error(request, erro)
        else:
            try:
                nova_cat = Categoria.objects.get(id=nova_categoria_id, empresa=empresa)
                nome_cat = f'{nova_cat.classificacao} {nova_cat.nome}'.strip()
            except Categoria.DoesNotExist:
                nome_cat = str(nova_categoria_id)
            messages.success(
                request,
                f'Categoria alterada para "{nome_cat}" em {n} lançamento(s).',
            )
        return redirect(voltar_url)

    resultado = listar_lancamentos_celula_fluxo(
        empresa, ano, mes, categoria_id, bloco,
        periodo_inicio=periodo_inicio,
        periodo_fim=periodo_fim,
        busca_descricao=busca_descricao,
    )
    di, df = resultado['data_inicio'], resultado['data_fim']
    categoria_label = f'{categoria.classificacao} {categoria.nome}'.strip()
    if periodo_personalizado:
        periodo_display = f'{di.strftime("%d/%m/%Y")} — {df.strftime("%d/%m/%Y")}'
    else:
        periodo_display = f'{MESES_NOME[mes - 1]}/{ano}'

    if bloco in ('receita', 'estorno'):
        legenda = 'recebido no mês'
        q_lista = {
            'categoria': categoria_id,
            'data_inicio': '2000-01-01',
            'data_fim': df.isoformat(),
            'recebimento_inicio': di.isoformat(),
            'recebimento_fim': df.isoformat(),
            'status': 'pago',
            'per_page': '100',
        }
        link_externa = reverse('contasareceber:crlistar')
    else:
        legenda = 'pago no mês (data pagamento)'
        q_lista = {
            'categoria': categoria_id,
            'filtro_data': 'pagamento',
            'data_inicio': di.isoformat(),
            'data_fim': df.isoformat(),
            'status': 'pago',
            'per_page': '100',
        }
        link_externa = reverse('contasapagar:listaAPagar')
    if busca_descricao:
        q_lista['search'] = busca_descricao
    link_externa += '?' + urlencode(q_lista)

    conferencia_ca = None
    if bloco == 'receita' and params.get('conferir_ca') == '1':
        try:
            from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
            from dashboard.conta_azul.conferencia_receitas import comparar_ca_sf_categoria_periodo

            conferencia_ca = comparar_ca_sf_categoria_periodo(
                empresa,
                ContaAzulClient.para_empresa(empresa),
                di,
                df,
                categoria,
                usar_cache=True,
            )
        except ContaAzulAPIError:
            conferencia_ca = None

    return render(
        request,
        'fluxo_de_caixa/lancamentos_celula.html',
        {
            'empresa': empresa,
            'ano': ano,
            'mes': mes,
            'mes_nome': MESES_NOME[mes - 1],
            'meses_nome': MESES_NOME,
            'anos_disponiveis': range(2020, datetime.now().year + 2),
            'periodo_display': periodo_display,
            'periodo_personalizado': periodo_personalizado,
            'filtro_data_inicio': di.isoformat(),
            'filtro_data_fim': df.isoformat(),
            'bloco': bloco,
            'categoria': categoria,
            'categoria_label': categoria_label,
            'resultado': resultado,
            'legenda_regime': legenda,
            'link_lista_externa': link_externa,
            'tipo_categoria_bloco': tipo_categoria_para_bloco(bloco),
            'busca_descricao': busca_descricao,
            'lancamentos_query': request.GET.urlencode(),
            'conferencia_ca': conferencia_ca,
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
        empresa=empresa,
        sintetico='A',
    ).filter(
        Q(nome__icontains=termo) | Q(classificacao__icontains=termo)
    )
    tipo_filtro = (request.GET.get('tipo') or '').strip().upper()
    if tipo_filtro:
        categorias = categorias.filter(tipo=tipo_filtro)
    categorias = categorias.order_by('tipo', 'nome')[:20]

    categorias_data = []
    for categoria in categorias:
        tipo_display = {
            'R': 'Receita',
            'T': 'Estorno de receita',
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
