"""API só de leitura da tabela de preços, protegida por chave (header Authorization: Bearer <chave>)."""
from __future__ import annotations

import unicodedata
from functools import wraps

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from .models import Cabecalho, ChaveApiPrecos, Convenio, TabelaPreco

LIMITE_PADRAO = 20
LIMITE_MAX = 100


def _norm(texto) -> str:
    return unicodedata.normalize('NFKD', str(texto or '')).encode('ascii', 'ignore').decode().lower().strip()


def _erro(status: int, mensagem: str) -> JsonResponse:
    return JsonResponse({'erro': mensagem}, status=status, json_dumps_params={'ensure_ascii': False})


def _ok(dados: dict) -> JsonResponse:
    resp = JsonResponse(dados, json_dumps_params={'ensure_ascii': False})
    resp['Cache-Control'] = 'no-store'
    return resp


def chave_required(view):
    @require_GET
    @wraps(view)
    def _wrapped(request, *args, **kwargs):
        auth = request.headers.get('Authorization', '')
        chave = auth[7:].strip() if auth.lower().startswith('bearer ') else request.headers.get('X-API-Key', '').strip()
        if not chave:
            return _erro(401, 'Informe a chave no header Authorization: Bearer <chave>.')
        reg = ChaveApiPrecos.objects.filter(hash=ChaveApiPrecos.gerar_hash(chave), ativa=True).first()
        if not reg:
            return _erro(401, 'Chave inválida ou desativada.')
        agora = timezone.now()
        if not reg.ultimo_uso or (agora - reg.ultimo_uso).total_seconds() > 60:
            ChaveApiPrecos.objects.filter(pk=reg.pk).update(ultimo_uso=agora)
        request.chave_api = reg
        return view(request, *args, **kwargs)

    return _wrapped


def _brl(valor) -> str | None:
    if valor is None:
        return None
    return f'{valor:,.2f}'.replace(',', 'X').replace('.', ',').replace('X', '.')


def _num(valor):
    return float(valor) if valor is not None else None


@chave_required
def convenios(request):
    """Convênios e tabelas (cabeçalhos) da empresa da chave."""
    empresa_id = request.chave_api.empresa_id
    tabelas: dict[int, list] = {}
    for c in Cabecalho.objects.filter(empresa_id=empresa_id).order_by('nome_tabela'):
        tabelas.setdefault(c.convenio_id, []).append({'id': c.pk, 'nome': c.nome_tabela})
    ids = set(TabelaPreco.objects.filter(empresa_id=empresa_id).values_list('convenio_id', flat=True))
    itens = [{'id': cv.pk, 'nome': cv.nome, 'tabelas': tabelas.get(cv.pk, [])}
             for cv in Convenio.objects.filter(pk__in=ids).order_by('nome')]
    return _ok({'total': len(itens), 'convenios': itens})


@chave_required
def precos(request):
    """
    Busca preços.  Parâmetros (todos opcionais):
      q         texto no nome do serviço ou no código (sem acento, todas as palavras); aceita também busca/servico/search
      codigo    código exato do serviço
      convenio  id ou nome do convênio
      tabela    id do cabeçalho (tabela)
      limite    1 a 100 (padrão 20)
    """
    g = request.GET
    try:
        limite = max(1, min(LIMITE_MAX, int(g.get('limite') or LIMITE_PADRAO)))
    except ValueError:
        return _erro(400, 'limite deve ser um número de 1 a 100.')
    qs = TabelaPreco.objects.filter(empresa_id=request.chave_api.empresa_id).select_related(
        'convenio', 'cabecalho', 'codigo_servico').order_by('convenio__nome', 'codigo_servico__servicos')
    conv = (g.get('convenio') or '').strip()
    if conv:
        qs = qs.filter(convenio_id=int(conv)) if conv.isdigit() else qs.filter(convenio__nome__iexact=conv)
    tab = (g.get('tabela') or '').strip()
    if tab:
        if not tab.isdigit():
            return _erro(400, 'tabela deve ser o id da tabela (veja /convenios/).')
        qs = qs.filter(cabecalho_id=int(tab))
    codigo = (g.get('codigo') or '').strip()
    if codigo:
        qs = qs.filter(codigo_servico__codigo=codigo)

    texto = next((g.get(k) for k in ('q', 'busca', 'servico', 'search') if g.get(k)), '')
    palavras = _norm(texto).split()
    itens, total = [], 0
    for t in qs.iterator():
        if palavras:
            alvo = _norm(f'{t.codigo_servico.codigo} {t.codigo_servico.servicos}')
            if not all(p in alvo for p in palavras):
                continue
        total += 1
        if len(itens) < limite:
            itens.append({
                'id': t.pk,
                'codigo': t.codigo_servico.codigo,
                'servico': t.codigo_servico.servicos,
                'convenio': t.convenio.nome, 'convenio_id': t.convenio_id,
                'tabela': t.cabecalho.nome_tabela if t.cabecalho else None, 'tabela_id': t.cabecalho_id,
                'preco': _num(t.preco_apartamento),  # preço principal (sem contraste)
                'preco_formatado': _brl(t.preco_apartamento),
                'preco_sem_contraste': _num(t.preco_apartamento),
                'preco_com_contraste': _num(t.preco_enfermaria),
            })
    return _ok({'total': total, 'retornados': len(itens), 'moeda': 'BRL', 'itens': itens})


# ---------------------------------------------------------------- tela de chaves (usuário logado)

def chaves(request):
    """Gerar, listar e desativar chaves da API (superusuário ou login Saude)."""
    from django.contrib import messages
    from django.shortcuts import redirect, render

    from empresa.models import Empresa

    from .permissoes import usuario_pode_editar_tabela_preco_grid

    if not usuario_pode_editar_tabela_preco_grid(request.user):
        messages.error(request, 'Sem permissão para gerenciar a API de preços.')
        return redirect('servicos_medicos:tabela_list')
    empresa_id = request.session.get('empresa_id')
    empresa = Empresa.objects.filter(pk=empresa_id).first() if empresa_id else None
    if not empresa:
        messages.warning(request, 'Selecione uma empresa.')
        return redirect('servicos_medicos:tabela_list')

    nova_chave = None
    if request.method == 'POST':
        acao = request.POST.get('acao')
        if acao == 'criar':
            nome = (request.POST.get('nome') or '').strip() or 'Integração'
            _, nova_chave = ChaveApiPrecos.criar(empresa, nome, request.user)
            messages.success(request, f'Chave "{nome}" criada. Copie agora: ela não será mostrada de novo.')
        elif acao in ('desativar', 'ativar'):
            ChaveApiPrecos.objects.filter(pk=request.POST.get('id'), empresa=empresa).update(ativa=(acao == 'ativar'))
            messages.success(request, 'Chave atualizada.')
            return redirect('servicos_medicos:api_chaves')
    base = request.build_absolute_uri('/api/precos/v1/')
    return render(request, 'servicos_medicos/api_chaves.html', {
        'chaves': ChaveApiPrecos.objects.filter(empresa=empresa), 'nova_chave': nova_chave,
        'empresa': empresa, 'base': base,
    })
