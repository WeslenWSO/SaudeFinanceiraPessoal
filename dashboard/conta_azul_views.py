"""Views Conta Azul — configuração por empresa, OAuth e sincronização."""

from __future__ import annotations

import logging
import threading
import uuid
from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import quote

from dateutil.relativedelta import relativedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, OperationalError
from django.db.utils import ProgrammingError
from django.db.models import Q
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.http import FileResponse, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from dashboard.conta_azul.dashboards import montar_dashboard_por_tipo
from dashboard.services.montar_visao_geral import REGIMES, montar_visao_geral, visao_financeira_vazia
from dashboard.conta_azul.client import ContaAzulAPIError, ContaAzulClient
from dashboard.conta_azul.conferencia_grupos import conferir_grupos_mes
from dashboard.conta_azul.conferencia_receitas import (
    _titulos_ca_recebidos,
    alinhar_baixas_fluxo_car_ca,
    conferir_convenios_grupo_mes,
    conferir_receitas_mes,
)
from dashboard.conta_azul.varredura_receitas import (
    aplicar_correcoes_locais_receitas,
    invalidar_cache_ca_recebidos,
    varredura_receitas_mes,
)
from dashboard.conta_azul.config import gravar_tokens, limpar_tokens, obter_ou_criar_config
from dashboard.conta_azul.oauth import (
    BOOKMARKLET_CONTA_AZUL,
    ContaAzulOAuthError,
    extrair_parametros_oauth,
    gerar_state,
    trocar_codigo_por_tokens,
    url_autorizacao,
    validar_state_oauth,
)
from dashboard.conta_azul.catalogos_fiscais import (
    listar_c_class_trib,
    listar_codigo_servico_municipal,
    listar_indicador_operacao,
    listar_nbs,
    sugestoes_por_lei_116,
)
from dashboard.conta_azul.opcoes_sync_form import (
    SYNC_FLAGS_PADRAO,
    alguma_flag_ativa,
    dica_atualizar_pos_sync,
    flags_from_post,
    flags_para_template,
    montar_opcoes_sync,
    precisa_periodo,
    query_flags,
    resumo_flags,
)
from dashboard.conta_azul.periodo_sync import MAX_DIAS_SYNC_CONTA_AZUL, parse_periodo_sync, periodo_sync_padrao
from dashboard.conta_azul.conciliacao import (
    contas_bancarias_conciliacao,
    lancamento_eh_cartao_destaque,
    montar_divergencias_ca,
    montar_fila_lancamentos,
    montar_resumo_conta,
    serializar_sugestao,
    sugerir_titulos_para_lancamento,
)
from dashboard.conta_azul.servicos import (
    enviar_fiscal_servico,
    enviar_servicos_pendentes,
    enviar_servicos_selecionados,
    importar_servicos,
    replicar_fiscal_servicos,
)
from extrato.models import Lancamento
from extrato.services.stone_conciliacao_previa import conciliar_stone_lancamento
from dashboard.conta_azul.sync import (
    mensagem_resultado_sync,
    mensagem_sync_para_usuario,
    sincronizar_conta_azul,
)
from dashboard.conta_azul.sync_result_cache import aplicar_mensagem_sync_cache, gravar_mensagem_sync
from dashboard.conta_azul_forms import ContaAzulConfigForm, ServicoContaAzulFiscalForm
from dashboard.models import ContaAzulConfig, ServicoContaAzul
from empresa.models import Empresa

logger = logging.getLogger(__name__)


def _disparar_sync_conta_azul(empresa_id: int, opcoes: dict) -> None:
    from dashboard.conta_azul.disparar_sync import disparar_sync_conta_azul

    disparar_sync_conta_azul(empresa_id, opcoes)


def _empresa_autorizada(request, empresa: Empresa) -> bool:
    if request.user.is_superuser:
        return True
    sid = request.session.get('empresa_id')
    try:
        return int(sid) == int(empresa.pk)
    except (TypeError, ValueError):
        return str(sid) == str(empresa.pk)


def _parse_servico_ids_post(request) -> list[int]:
    ids: list[int] = []
    for raw in request.POST.getlist('servico_ids'):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    return ids


@login_required
def conta_azul_config(request, pk):
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão para configurar esta empresa.')
        return redirect('empresa:lista')

    config = obter_ou_criar_config(empresa)

    if request.method == 'POST':
        form = ContaAzulConfigForm(request.POST, instance=config)
        if form.is_valid():
            form.save()
            messages.success(request, 'Configuração Conta Azul salva.')
            return redirect('empresa:conta_azul_config', pk=pk)
        messages.error(request, 'Corrija os erros do formulário.')
    else:
        form = ContaAzulConfigForm(instance=config)

    return render(
        request,
        'empresa/conta_azul_config.html',
        {
            'empresa': empresa,
            'form': form,
            'config': config,
            'redirect_efetivo': config.redirect_uri_efetiva(),
            'url_oauth_preview': url_autorizacao(config, state='...') if config.credenciais_preenchidas() else '',
            'descricao': f'Conta Azul — {empresa.razao}',
        },
    )


def _conectar_com_codigo(request, empresa, config, code: str, *, state: str = '') -> bool:
    code = (code or '').strip()
    if not code:
        messages.error(request, 'Informe o código de autorização (parâmetro code= na URL).')
        return False
    if state and not validar_state_oauth(config, state):
        messages.error(
            request,
            'State OAuth não confere. Clique em Conectar novamente e use o código da autorização mais recente.',
        )
        return False
    try:
        payload = trocar_codigo_por_tokens(config, code=code)
        gravar_tokens(
            config,
            access_token=payload.get('access_token', ''),
            refresh_token=payload.get('refresh_token', ''),
            expires_in=int(payload.get('expires_in', 3600)),
        )
        config.oauth_state = ''
        config.save(update_fields=['oauth_state', 'atualizado_em'])
        messages.success(request, f'Conta Azul conectada para {empresa.razao}.')
        return True
    except (ContaAzulOAuthError, ContaAzulAPIError) as exc:
        messages.error(request, f'Erro ao conectar: {exc}')
        return False


@login_required
@require_POST
def conta_azul_trocar_codigo(request, pk):
    """Cole o code ou a URL completa após autorizar (fluxo DEV → redirect contaazul.com)."""
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')
    config = obter_ou_criar_config(empresa)
    bruto = (request.POST.get('authorization_code') or request.POST.get('oauth_callback') or '').strip()
    code, state = extrair_parametros_oauth(bruto)
    if _conectar_com_codigo(request, empresa, config, code, state=state):
        return redirect('empresa:conta_azul_config', pk=pk)
    if config.em_desenvolvimento():
        return redirect('empresa:conta_azul_oauth_dev', pk=pk)
    return redirect('empresa:conta_azul_config', pk=pk)


@login_required
@require_GET
def conta_azul_oauth_iniciar(request, pk):
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')

    config = obter_ou_criar_config(empresa)
    if not config.credenciais_preenchidas():
        messages.error(request, 'Informe Client ID e Client Secret antes de conectar.')
        return redirect('empresa:conta_azul_config', pk=pk)

    state = gerar_state()
    config.oauth_state = state
    config.save(update_fields=['oauth_state', 'atualizado_em'])
    request.session['conta_azul_oauth_empresa_id'] = empresa.pk
    request.session['conta_azul_oauth_state'] = state

    if config.em_desenvolvimento():
        return redirect('empresa:conta_azul_oauth_dev', pk=pk)

    return redirect(url_autorizacao(config, state=state))


@login_required
def conta_azul_oauth_dev(request, pk):
    """Assistente OAuth para app Conta Azul em modo desenvolvimento (redirect → contaazul.com)."""
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')

    config = obter_ou_criar_config(empresa)
    if not config.em_desenvolvimento():
        return redirect('empresa:conta_azul_oauth_iniciar', pk=pk)
    if not config.credenciais_preenchidas():
        messages.error(request, 'Informe Client ID e Client Secret antes de conectar.')
        return redirect('empresa:conta_azul_config', pk=pk)

    if not (config.oauth_state or '').strip():
        state = gerar_state()
        config.oauth_state = state
        config.save(update_fields=['oauth_state', 'atualizado_em'])
        request.session['conta_azul_oauth_empresa_id'] = empresa.pk
        request.session['conta_azul_oauth_state'] = state

    state = config.oauth_state
    redirect_captura = config.redirect_uri_dev_captura(request.build_absolute_uri('/'))
    url_auth = url_autorizacao(config, state=state)
    url_auth_captura = url_autorizacao(config, state=state, redirect_uri=redirect_captura)

    if request.method == 'POST':
        bruto = (request.POST.get('oauth_callback') or '').strip()
        code, state_url = extrair_parametros_oauth(bruto)
        if _conectar_com_codigo(request, empresa, config, code, state=state_url):
            request.session.pop('conta_azul_oauth_state', None)
            request.session.pop('conta_azul_oauth_empresa_id', None)
            return redirect('empresa:conta_azul_config', pk=pk)
    else:
        bruto = ''

    return render(
        request,
        'empresa/conta_azul_oauth_dev.html',
        {
            'empresa': empresa,
            'config': config,
            'url_auth': url_auth,
            'url_auth_captura': url_auth_captura,
            'redirect_efetivo': config.redirect_uri_efetiva(),
            'redirect_captura': redirect_captura,
            'bookmarklet_href': BOOKMARKLET_CONTA_AZUL,
            'descricao': f'Conectar Conta Azul (DEV) — {empresa.razao}',
            'oauth_callback_valor': bruto,
            'empresa_pk': empresa.pk,
        },
    )


@require_GET
def conta_azul_oauth_dev_captura(request):
    """Página de retorno OAuth local — exibe popup com o code (cadastrar URL no portal Conta Azul)."""
    code = (request.GET.get('code') or '').strip()
    state = (request.GET.get('state') or '').strip()
    oauth_error = (request.GET.get('error') or '').strip()
    oauth_error_desc = (request.GET.get('error_description') or oauth_error).strip()
    empresa_id = request.session.get('conta_azul_oauth_empresa_id')
    return render(
        request,
        'empresa/conta_azul_oauth_dev_captura.html',
        {
            'code': code,
            'state': state,
            'oauth_error': oauth_error,
            'oauth_error_desc': oauth_error_desc,
            'empresa_id': empresa_id,
            'url_completa': request.build_absolute_uri(),
        },
    )


@login_required
@require_GET
def conta_azul_oauth_callback(request):
    oauth_error = (request.GET.get('error') or '').strip()
    if oauth_error:
        desc = (request.GET.get('error_description') or oauth_error).strip()
        empresa_id = request.session.get('conta_azul_oauth_empresa_id')
        if oauth_error == 'redirect_mismatch':
            messages.error(
                request,
                'Redirect URI não confere com o cadastro no Portal Conta Azul. '
                'Copie o "Redirect em uso" desta tela e cadastre exatamente igual no portal, '
                'depois salve e clique em Reconectar.',
            )
        else:
            messages.error(request, f'Autorização recusada: {desc}')
        request.session.pop('conta_azul_oauth_state', None)
        if empresa_id:
            return redirect('empresa:conta_azul_config', pk=empresa_id)
        return redirect('empresa:lista')

    code = (request.GET.get('code') or '').strip()
    state = (request.GET.get('state') or '').strip()
    sess_state = (request.session.get('conta_azul_oauth_state') or '').strip()
    empresa_id = request.session.get('conta_azul_oauth_empresa_id')

    if not code or not state or state != sess_state or not empresa_id:
        messages.error(request, 'Autorização inválida ou expirada. Tente conectar novamente.')
        return redirect('empresa:lista')

    empresa = get_object_or_404(Empresa, pk=empresa_id)
    config = obter_ou_criar_config(empresa)

    try:
        if _conectar_com_codigo(request, empresa, config, code, state=state):
            pass
    finally:
        request.session.pop('conta_azul_oauth_state', None)
        request.session.pop('conta_azul_oauth_empresa_id', None)
    return redirect('empresa:conta_azul_config', pk=empresa_id)


@login_required
@require_POST
def conta_azul_desconectar(request, pk):
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')
    try:
        config = empresa.conta_azul_config
        limpar_tokens(config)
        messages.info(request, 'Conta Azul desconectada (credenciais mantidas).')
    except ContaAzulConfig.DoesNotExist:
        pass
    return redirect('empresa:conta_azul_config', pk=pk)


@login_required
@require_POST
def conta_azul_testar(request, pk):
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')
    try:
        client = ContaAzulClient.para_empresa(empresa)
        client.testar_conexao()
        messages.success(request, 'Conexão com a API Conta Azul OK.')
    except ContaAzulAPIError as exc:
        messages.error(request, f'Falha no teste: {exc}')
    return redirect('empresa:conta_azul_config', pk=pk)


@login_required
def conta_azul_sincronizar(request, pk):
    from django.db import close_old_connections

    close_old_connections()
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')

    hoje = date.today()
    config = obter_ou_criar_config(empresa)
    if request.method == 'POST':
        if not config.tem_refresh_token():
            messages.error(
                request,
                'Conta Azul ainda não está conectada (OAuth). '
                'Abra a configuração, clique em Conectar/Reconectar ou cole o código manual.',
            )
            return redirect('empresa:conta_azul_config', pk=pk)
        data_de_str = request.POST.get('data_de')
        data_ate_str = request.POST.get('data_ate')
        try:
            data_de, data_ate = parse_periodo_sync(data_de_str, data_ate_str, hoje=hoje)
        except ValueError as exc:
            messages.error(request, str(exc))
            return render(
                request,
                'empresa/conta_azul_sincronizar.html',
                _ctx_conta_azul_sincronizar(
                    empresa,
                    config,
                    data_de=data_de_str,
                    data_ate=data_ate_str,
                    sync_flags=flags_from_post(request),
                ),
            )

        flags = flags_from_post(request)
        if not alguma_flag_ativa(flags):
            messages.error(request, 'Marque pelo menos uma opção em «O que sincronizar».')
            return render(
                request,
                'empresa/conta_azul_sincronizar.html',
                _ctx_conta_azul_sincronizar(
                    empresa,
                    config,
                    data_de=data_de_str,
                    data_ate=data_ate_str,
                    sync_flags=flags,
                ),
            )
        if precisa_periodo(flags) and (not data_de or not data_ate):
            messages.error(request, 'Informe o período De/Até para as opções marcadas.')
            return render(
                request,
                'empresa/conta_azul_sincronizar.html',
                _ctx_conta_azul_sincronizar(
                    empresa,
                    config,
                    data_de=data_de_str,
                    data_ate=data_ate_str,
                    sync_flags=flags,
                ),
            )

        try:
            receitas_todos = request.POST.get('receitas_todos_status') == 'on'
            opcoes = montar_opcoes_sync(
                flags,
                data_de=data_de,
                data_ate=data_ate,
                receitas_todos_status=receitas_todos,
            )
            _disparar_sync_conta_azul(empresa.pk, opcoes)
            periodo_txt = (
                f' Período: {data_de.strftime("%d/%m/%Y")} a {data_ate.strftime("%d/%m/%Y")}.'
                if precisa_periodo(flags)
                else ''
            )
            msg = (
                'Sincronização Conta Azul iniciada em segundo plano. '
                f'Itens: {resumo_flags(flags)}.{periodo_txt} '
                f'{dica_atualizar_pos_sync(flags)} '
                'Quando terminar, atualize esta página ou Notas Fiscais para ver o resultado da integração.'
            )
            messages.info(request, msg)
        except Exception as exc:
            messages.error(request, f'Não foi possível iniciar a sincronização: {exc}')
        q = (
            f"?data_de={data_de.isoformat()}&data_ate={data_ate.isoformat()}"
            f"&{query_flags(flags)}"
        )
        if receitas_todos:
            q += '&receitas_todos_status=1'
        return redirect(f"{reverse('empresa:conta_azul_sincronizar', kwargs={'pk': pk})}{q}")

    aplicar_mensagem_sync_cache(request, empresa.pk)

    data_de_g = request.GET.get('data_de')
    data_ate_g = request.GET.get('data_ate')
    receitas_todos_g = request.GET.get('receitas_todos_status') == '1'
    return render(
        request,
        'empresa/conta_azul_sincronizar.html',
        _ctx_conta_azul_sincronizar(
            empresa,
            config,
            data_de=data_de_g,
            data_ate=data_ate_g,
            hoje=hoje,
            sync_flags=flags_para_template(request),
            receitas_todos_status=receitas_todos_g,
        ),
    )


def _ctx_conta_azul_sincronizar(
    empresa,
    config,
    *,
    data_de=None,
    data_ate=None,
    hoje: date | None = None,
    sync_flags: dict | None = None,
    receitas_todos_status: bool = False,
) -> dict:
    hoje = hoje or date.today()
    padrao_de, padrao_ate = periodo_sync_padrao(hoje)
    de_str = (str(data_de).strip() if data_de else '') or padrao_de.isoformat()
    ate_str = (str(data_ate).strip() if data_ate else '') or padrao_ate.isoformat()
    try:
        parse_periodo_sync(de_str, ate_str, hoje=hoje)
    except ValueError:
        de_str, ate_str = padrao_de.isoformat(), padrao_ate.isoformat()
    flags = dict(SYNC_FLAGS_PADRAO) if sync_flags is None else sync_flags
    return {
        'empresa': empresa,
        'config': config,
        'descricao': f'Sincronizar Conta Azul — {empresa.razao}',
        'data_de_str': de_str,
        'data_ate_str': ate_str,
        'max_dias_sync': MAX_DIAS_SYNC_CONTA_AZUL,
        'sync_flags': flags,
        'receitas_todos_status': receitas_todos_status,
    }


@login_required
def conta_azul_conferencia_grupos(request, pk):
    """Conta Azul × SF — totais por grupo (pagas no período)."""
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')

    hoje = date.today()
    config = obter_ou_criar_config(empresa)
    de_str = request.GET.get('data_de') or request.POST.get('data_de')
    ate_str = request.GET.get('data_ate') or request.POST.get('data_ate')
    padrao_de, padrao_ate = periodo_sync_padrao(hoje)
    try:
        data_de, data_ate = parse_periodo_sync(de_str, ate_str, hoje=hoje)
    except ValueError as exc:
        data_de, data_ate = padrao_de, padrao_ate
        if request.method == 'POST':
            messages.error(request, str(exc))

    if request.method == 'POST' and request.POST.get('acao') == 'sincronizar':
        if not config.tem_refresh_token():
            messages.error(request, 'Conecte o Conta Azul antes de sincronizar.')
        else:
            _disparar_sync_conta_azul(
                empresa.pk,
                {
                    'cadastros': True,
                    'receitas': False,
                    'despesas': True,
                    'transferencias': False,
                    'vendas': False,
                    'nfse_prestador': False,
                    'data_de': data_de,
                    'data_ate': data_ate,
                },
            )
            messages.info(
                request,
                'Reimportação de despesas iniciada (com cadastros). '
                'Aguarde 2–3 minutos e atualize esta página.',
            )
        return redirect(
            f"{reverse('empresa:conta_azul_conferencia_grupos', kwargs={'pk': pk})}"
            f'?data_de={data_de.isoformat()}&data_ate={data_ate.isoformat()}'
        )

    conferencia = None
    fluxo_mes = None
    erro_api = ''
    if config.tem_refresh_token():
        try:
            conferencia = conferir_grupos_mes(empresa, data_de=data_de, data_ate=data_ate)
        except ContaAzulAPIError as exc:
            erro_api = str(exc)
    else:
        erro_api = 'Conta Azul não conectada.'

    # Um mês civil fechado → comparar também com TOTAL SAÍDAS do fluxo
    from calendar import monthrange

    from fluxo_de_caixa.services.montar_fluxo_mensal import totais_fluxo_mes

    if (
        data_de.day == 1
        and data_de.year == data_ate.year
        and data_de.month == data_ate.month
        and data_ate.day == monthrange(data_de.year, data_de.month)[1]
    ):
        fluxo_mes = totais_fluxo_mes(empresa, data_de.year, data_de.month)
        if conferencia and fluxo_mes:
            fluxo_mes['dif_ca_fluxo'] = conferencia['total_ca'] - fluxo_mes['total_saidas']
            fluxo_mes['dif_conferencia_ca_sf'] = conferencia['diferenca_total']

    rastreio = None
    if (
        fluxo_mes
        and conferencia
        and abs(fluxo_mes.get('dif_ca_fluxo') or 0) > Decimal('0.01')
        and config.tem_refresh_token()
        and (request.GET.get('rastrear') or '').strip() == '1'
    ):
        from dashboard.conta_azul.rastrear_dif_fluxo import rastrear_dif_ca_fluxo_mes

        try:
            rastreio = rastrear_dif_ca_fluxo_mes(empresa, data_de.year, data_de.month)
        except ContaAzulAPIError as exc:
            if not erro_api:
                erro_api = str(exc)

    from fluxo_de_caixa.services.montar_fluxo_mensal import MESES_NOME

    ano_atalhos = data_de.year
    meses_atalhos = []
    for m in range(1, 13):
        ult = monthrange(ano_atalhos, m)[1]
        meses_atalhos.append({
            'numero': m,
            'nome': MESES_NOME[m - 1],
            'data_de': date(ano_atalhos, m, 1),
            'data_ate': date(ano_atalhos, m, ult),
        })

    return render(
        request,
        'empresa/conta_azul_conferencia_grupos.html',
        {
            'empresa': empresa,
            'config': config,
            'data_de': data_de,
            'data_ate': data_ate,
            'conferencia': conferencia,
            'fluxo_mes': fluxo_mes,
            'erro_api': erro_api,
            'max_dias_sync': MAX_DIAS_SYNC_CONTA_AZUL,
            'meses_atalhos': meses_atalhos,
            'ano_atalhos': ano_atalhos,
            'rastreio': rastreio,
        },
    )


@login_required
def conta_azul_conferencia_receitas(request, pk):
    """Receitas: Conta Azul × fluxo SF — data de recebimento (regime de caixa)."""
    from fluxo_de_caixa.services.montar_fluxo_mensal import MESES_NOME

    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')

    hoje = date.today()
    config = obter_ou_criar_config(empresa)
    de_str = request.GET.get('data_de') or request.POST.get('data_de')
    ate_str = request.GET.get('data_ate') or request.POST.get('data_ate')
    padrao_de, padrao_ate = periodo_sync_padrao(hoje)
    try:
        data_de, data_ate = parse_periodo_sync(de_str, ate_str, hoje=hoje)
    except ValueError as exc:
        data_de, data_ate = padrao_de, padrao_ate
        if request.method == 'POST':
            messages.error(request, str(exc))

    detalhe_convenios = (request.GET.get('convenios') or '').strip() == '1'

    if request.method == 'POST' and request.POST.get('acao') == 'sincronizar':
        if not config.tem_refresh_token():
            messages.error(request, 'Conecte o Conta Azul antes de sincronizar.')
        else:
            opcoes = {
                'cadastros': True,
                'receitas': True,
                'despesas': False,
                'transferencias': False,
                'vendas': False,
                'nfse_prestador': False,
                'data_de': data_de,
                'data_ate': data_ate,
                'receitas_por_recebimento': True,
                'receitas_somente_recebidos': True,
            }
            _disparar_sync_conta_azul(empresa.pk, opcoes)
            messages.info(
                request,
                'Reimportação de receitas (data de recebimento) em andamento. '
                'Aguarde 2–3 minutos e atualize. Se ainda houver diferença, use «Alinhar baixas».',
            )
        return redirect(
            f"{reverse('empresa:conta_azul_conferencia_receitas', kwargs={'pk': pk})}"
            f'?data_de={data_de.isoformat()}&data_ate={data_ate.isoformat()}'
        )

    if request.method == 'POST' and request.POST.get('acao') == 'alinhar_baixas':
        stats = alinhar_baixas_fluxo_car_ca(empresa, data_de, data_ate)
        invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
        messages.success(
            request,
            f'Baixas ajustadas: {stats["ajustados"]} '
            f'(candidatos {stats["candidatos"]}, multi-baixa ignorados {stats["ignorados_multi_baixa"]}).',
        )
        return redirect(
            f"{reverse('empresa:conta_azul_conferencia_receitas', kwargs={'pk': pk})}"
            f'?data_de={data_de.isoformat()}&data_ate={data_ate.isoformat()}'
        )

    varredura_resultado = None
    if request.method == 'POST' and request.POST.get('acao') == 'varredura':
        if not config.tem_refresh_token():
            messages.error(request, 'Conecte o Conta Azul antes da varredura.')
        else:
            try:
                somente_local = request.POST.get('somente_local') == '1'
                if somente_local:
                    ca_loc = {}
                    try:
                        ca_loc = _titulos_ca_recebidos(
                            empresa,
                            ContaAzulClient.para_empresa(empresa),
                            data_de,
                            data_ate,
                        )
                    except ContaAzulAPIError:
                        pass
                    loc = aplicar_correcoes_locais_receitas(
                        empresa, data_de, data_ate, ca_titulos=ca_loc or None
                    )
                    invalidar_cache_ca_recebidos(empresa, data_de, data_ate)
                    varredura_resultado = {'locais': loc, 'somente_local': True}
                    al = loc.get('alinhar') or {}
                    rc = loc.get('reconciliar') or {}
                    co = loc.get('consolidar') or {}
                    eq = loc.get('equalizar') or {}
                    dd = loc.get('deduplicar') or {}
                    messages.success(
                        request,
                        f'Correções: {dd.get("removidas", 0)} baixa(s) duplicada(s), '
                        f'{eq.get("ajustados", 0)} equalizado(s) com CA, '
                        f'{al.get("ajustados", 0)} alinhada(s), '
                        f'{rc.get("ajustados", 0)} reconciliada(s), '
                        f'{co.get("consolidados", 0)} consolidada(s). '
                        f'Bloqueados (extrato): {eq.get("bloqueados_extrato", 0)}.',
                    )
                else:
                    varredura_resultado = varredura_receitas_mes(
                        empresa,
                        data_de=data_de,
                        data_ate=data_ate,
                        reimportar_ca=True,
                    )
                    if varredura_resultado.get('erro'):
                        messages.error(request, varredura_resultado['erro'])
                    else:
                        imp = varredura_resultado.get('import') or {}
                        loc = varredura_resultado.get('locais') or {}
                        al = loc.get('alinhar') or {}
                        dif_a = varredura_resultado.get('dif_antes')
                        dif_d = varredura_resultado.get('dif_depois')
                        messages.success(
                            request,
                            f'Varredura concluída. CAR: {imp.get("atualizados", 0)} atualizados, '
                            f'{imp.get("criados", 0)} criados. Baixas corrigidas: {al.get("ajustados", 0)}. '
                            f'Dif. CA−fluxo: R$ {dif_a:,.2f} → R$ {dif_d:,.2f}.'
                            if dif_a is not None and dif_d is not None
                            else 'Varredura concluída.',
                        )
            except ContaAzulAPIError as exc:
                messages.error(request, str(exc))
        return redirect(
            f"{reverse('empresa:conta_azul_conferencia_receitas', kwargs={'pk': pk})}"
            f'?data_de={data_de.isoformat()}&data_ate={data_ate.isoformat()}'
        )

    conferencia = None
    convenios = None
    erro_api = ''
    if config.tem_refresh_token():
        ca_titulos: dict | None = None
        erro_ca = ''
        try:
            client = ContaAzulClient.para_empresa(empresa)
            ca_titulos = _titulos_ca_recebidos(empresa, client, data_de, data_ate)
        except ContaAzulAPIError as exc:
            erro_ca = str(exc)
            erro_api = erro_ca
        conferencia = conferir_receitas_mes(
            empresa,
            data_de=data_de,
            data_ate=data_ate,
            ca_titulos=ca_titulos if ca_titulos is not None else {},
            erro_ca=erro_ca or None,
        )
        if detalhe_convenios and ca_titulos is not None:
            convenios = conferir_convenios_grupo_mes(
                empresa,
                data_de=data_de,
                data_ate=data_ate,
                grupo_prefixo='3.01',
                ca_titulos=ca_titulos,
            )
    else:
        erro_api = 'Conta Azul não conectada.'
        conferencia = conferir_receitas_mes(
            empresa,
            data_de=data_de,
            data_ate=data_ate,
            ca_titulos={},
            erro_ca='Conta Azul não conectada.',
        )

    ano_atalhos = data_de.year
    meses_atalhos = []
    for m in range(1, 13):
        ult = monthrange(ano_atalhos, m)[1]
        meses_atalhos.append({
            'numero': m,
            'nome': MESES_NOME[m - 1],
            'data_de': date(ano_atalhos, m, 1),
            'data_ate': date(ano_atalhos, m, ult),
        })

    return render(
        request,
        'empresa/conta_azul_conferencia_receitas.html',
        {
            'empresa': empresa,
            'config': config,
            'data_de': data_de,
            'data_ate': data_ate,
            'conferencia': conferencia,
            'convenios': convenios,
            'detalhe_convenios': detalhe_convenios,
            'erro_api': erro_api,
            'max_dias_sync': MAX_DIAS_SYNC_CONTA_AZUL,
            'meses_atalhos': meses_atalhos,
            'ano_atalhos': ano_atalhos,
        },
    )


@login_required
@require_POST
def conta_azul_sincronizar_dashboard(request):
    from datetime import timedelta

    from django.shortcuts import redirect as rd

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        messages.error(request, 'Selecione uma empresa.')
        return rd('empresa:lista')
    empresa = get_object_or_404(Empresa, pk=empresa_id)
    config = obter_ou_criar_config(empresa)
    if not config.tem_refresh_token():
        messages.error(
            request,
            'Conta Azul não conectada. Configure OAuth antes de sincronizar.',
        )
        return rd('empresa:conta_azul_config', pk=empresa_id)
    mes = int(request.GET.get('mes') or request.POST.get('mes') or date.today().month)
    ano = int(request.GET.get('ano') or request.POST.get('ano') or date.today().year)
    data_de = date(ano, mes, 1)
    if mes == 12:
        data_ate = date(ano, 12, 31)
    else:
        data_ate = date(ano, mes + 1, 1) - timedelta(days=1)
    try:
        stats = sincronizar_conta_azul(
            empresa,
            cadastros=True,
            receitas=True,
            despesas=True,
            transferencias=False,
            data_de=data_de,
            data_ate=data_ate,
        )
        nivel, texto = mensagem_resultado_sync(stats)
        getattr(messages, nivel)(request, texto)
    except OperationalError as exc:
        messages.error(
            request,
            'Falha de conexão com o banco durante a sincronização. '
            'No Render isso pode ocorrer em sync longos — aguarde e tente de novo. '
            f'Detalhe: {exc}',
        )
    except ContaAzulAPIError as exc:
        messages.error(request, f'Erro: {exc}')
    except Exception as exc:
        messages.error(request, f'Erro inesperado na sincronização: {exc}')
    from django.urls import reverse

    return rd(reverse('dashboard:index') + f'?mes={ano:04d}-{mes:02d}')


MESES_PT = (
    'Janeiro', 'Fevereiro', 'Março', 'Abril', 'Maio', 'Junho',
    'Julho', 'Agosto', 'Setembro', 'Outubro', 'Novembro', 'Dezembro',
)


def _contexto_dashboard_mensal(request):
    """Empresa da sessão + filtro mês/ano compartilhado pelos dashboards CA."""
    from calendar import monthrange

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return None, None

    empresa = get_object_or_404(Empresa, pk=empresa_id)
    hoje = date.today()
    try:
        ano_ref = int(request.GET.get('ano') or hoje.year)
        mes_ref = int(request.GET.get('mes') or hoje.month)
    except (TypeError, ValueError):
        ano_ref, mes_ref = hoje.year, hoje.month
    if mes_ref < 1 or mes_ref > 12:
        mes_ref = hoje.month
    if ano_ref < 2000 or ano_ref > 2100:
        ano_ref = hoje.year

    primeiro_mes = date(ano_ref, mes_ref, 1)
    ultimo_mes = date(ano_ref, mes_ref, monthrange(ano_ref, mes_ref)[1])
    titulo_mes = f'{MESES_PT[mes_ref - 1]} de {ano_ref}'
    meses_opcoes = list(enumerate(MESES_PT, start=1))

    ctx = {
        'empresa': empresa,
        'titulo_mes': titulo_mes,
        'mes_ref': mes_ref,
        'ano_ref': ano_ref,
        'meses_opcoes': meses_opcoes,
        'primeiro_mes': primeiro_mes,
        'ultimo_mes': ultimo_mes,
    }
    return empresa, ctx


def _parse_data_param(valor, fallback: date) -> date:
    if not valor:
        return fallback
    try:
        partes = str(valor).strip().split('-')
        if len(partes) == 3:
            return date(int(partes[0]), int(partes[1]), int(partes[2]))
    except (TypeError, ValueError):
        pass
    return fallback


def _parse_mes_ano_dashboard(request, hoje: date) -> tuple[int, int]:
    """Mês de referência: ?mes=YYYY-MM, ?mes=N&ano=Y ou legado data_inicio."""
    mes_raw = (request.GET.get('mes') or request.POST.get('mes') or '').strip()
    if mes_raw and '-' in mes_raw:
        try:
            partes = mes_raw.split('-', 1)
            ano = int(partes[0])
            mes = int(partes[1])
            if 2000 <= ano <= 2100 and 1 <= mes <= 12:
                return ano, mes
        except (TypeError, ValueError, IndexError):
            pass
    if mes_raw.isdigit():
        try:
            mes = int(mes_raw)
            ano = int(request.GET.get('ano') or hoje.year)
            if 2000 <= ano <= 2100 and 1 <= mes <= 12:
                return ano, mes
        except (TypeError, ValueError):
            pass
    if request.GET.get('data_inicio'):
        di = _parse_data_param(request.GET.get('data_inicio'), hoje)
        return di.year, di.month
    return hoje.year, hoje.month


def _url_mes_dashboard(request, ano: int, mes: int) -> str:
    q = request.GET.copy()
    q._mutable = True
    while q.pop('dia', None) is not None:
        pass
    q['mes'] = f'{ano:04d}-{mes:02d}'
    q.pop('data_inicio', None)
    q.pop('data_fim', None)
    q.pop('ano', None)
    return '?' + q.urlencode()


def _contexto_dashboard_intervalo(request):
    """Empresa da sessão + mês de referência + regime (Competência / Caixa realizado)."""
    from dashboard.periodo_dashboard import (
        MAX_INTERVALO_DASHBOARD_DIAS,
        parse_data_iso,
        titulo_periodo as formatar_titulo_periodo,
        validar_intervalo_dashboard,
    )

    empresa_id = request.session.get('empresa_id')
    if not empresa_id:
        return None, None

    empresa = get_object_or_404(Empresa, pk=empresa_id)
    hoje = date.today()
    ano_ref, mes_ref = _parse_mes_ano_dashboard(request, hoje)

    data_inicio = date(ano_ref, mes_ref, 1)
    data_fim = date(ano_ref, mes_ref, monthrange(ano_ref, mes_ref)[1])
    filtro_intervalo_personalizado = False

    di_raw = (request.GET.get('data_inicio') or '').strip()
    df_raw = (request.GET.get('data_fim') or '').strip()
    if di_raw or df_raw:
        if not di_raw or not df_raw:
            messages.warning(request, 'Informe as duas datas (De e Até) para o período personalizado.')
        else:
            di = parse_data_iso(di_raw)
            df = parse_data_iso(df_raw)
            if not di or not df:
                messages.warning(request, 'Datas inválidas. Use o formato correto (aaaa-mm-dd).')
            else:
                err = validar_intervalo_dashboard(di, df)
                if err:
                    messages.warning(request, err)
                else:
                    data_inicio, data_fim = di, df
                    filtro_intervalo_personalizado = True
                    ano_ref, mes_ref = data_fim.year, data_fim.month

    from dashboard.services.montar_visao_geral import REGIME_PADRAO

    regime = (request.GET.get('regime') or REGIME_PADRAO).strip().lower()
    if regime == 'geral':
        regime = REGIME_PADRAO
    if regime not in {r[0] for r in REGIMES}:
        regime = REGIME_PADRAO

    ref = date(ano_ref, mes_ref, 1)
    ant = ref - relativedelta(months=1)
    prox = ref + relativedelta(months=1)
    titulo_mes_ref = f'{MESES_PT[mes_ref - 1]} de {ano_ref}'
    mes_filtro = f'{ano_ref:04d}-{mes_ref:02d}'
    titulo_periodo = formatar_titulo_periodo(
        data_inicio,
        data_fim,
        mensal=not filtro_intervalo_personalizado,
    )

    ctx = {
        'empresa': empresa,
        'data_inicio': data_inicio,
        'data_fim': data_fim,
        'data_inicio_str': data_inicio.isoformat(),
        'data_fim_str': data_fim.isoformat(),
        'ano_ref': ano_ref,
        'mes_ref': mes_ref,
        'mes_filtro': mes_filtro,
        'titulo_mes_ref': titulo_mes_ref,
        'titulo_periodo': titulo_periodo,
        'filtro_intervalo_personalizado': filtro_intervalo_personalizado,
        'max_intervalo_dashboard_dias': MAX_INTERVALO_DASHBOARD_DIAS,
        'url_mes_anterior': _url_mes_dashboard(request, ant.year, ant.month),
        'url_mes_proximo': _url_mes_dashboard(request, prox.year, prox.month),
        'url_mes_calendario': _url_mes_dashboard(request, ano_ref, mes_ref),
        'regime': regime,
        'regimes': REGIMES,
    }
    return empresa, ctx


def _abas_dashboard_visiveis() -> tuple[bool, bool, bool]:
    from dashboard.analises_catalogo import (
        ABA_ANALISES_DASHBOARD_VISIVEL,
        ABA_FATURAMENTO_DASHBOARD_VISIVEL,
        ABA_FINANCEIRO_DASHBOARD_VISIVEL,
    )

    return (
        ABA_FINANCEIRO_DASHBOARD_VISIVEL,
        ABA_FATURAMENTO_DASHBOARD_VISIVEL,
        ABA_ANALISES_DASHBOARD_VISIVEL,
    )


def _aba_dashboard_padrao() -> str:
    fin, fat, ana = _abas_dashboard_visiveis()
    if fin:
        return 'financeiro'
    if fat:
        return 'faturamento'
    if ana:
        return 'analises'
    return 'analises'


def _aba_dashboard(request) -> str:
    fin, fat, ana = _abas_dashboard_visiveis()
    padrao = _aba_dashboard_padrao()

    aba = (request.GET.get('aba') or padrao).strip().lower()
    if aba in ('producao', 'producao_conferencia'):
        aba = 'analises'
    permitidas = set()
    if fin:
        permitidas.add('financeiro')
    if fat:
        permitidas.add('faturamento')
    if ana:
        permitidas.add('analises')
    if aba not in permitidas:
        aba = padrao
    return aba


def _url_aba_dashboard(request, aba: str) -> str:
    q = request.GET.copy()
    q['aba'] = aba
    return '?' + q.urlencode()


@login_required
def conta_azul_dashboard(request):
    """Dashboard inicial — abas Financeiro e Análises."""
    empresa, ctx = _contexto_dashboard_intervalo(request)
    if not empresa:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('empresa:lista')

    aba_ativa = _aba_dashboard(request)
    visao = None
    visao_faturamento = None
    try:
        if aba_ativa == 'financeiro':
            visao = montar_visao_geral(empresa, ctx['data_inicio'], ctx['data_fim'], ctx['regime'])
        elif aba_ativa == 'faturamento':
            from dashboard.montar_visao_faturamento import montar_visao_faturamento

            visao_faturamento = montar_visao_faturamento(
                empresa.pk,
                ctx['ano_ref'],
                ctx['mes_ref'],
                data_inicio=ctx['data_inicio'],
                data_fim=ctx['data_fim'],
            )
    except Exception as exc:
        logger.exception('Dashboard aba=%s empresa=%s', aba_ativa, empresa.pk)
        messages.error(request, f'Erro ao montar dashboard ({aba_ativa}): {exc}')
        if aba_ativa == 'faturamento':
            visao_faturamento = {
                'tem_dados': False,
                'data_inicio': ctx['data_inicio_str'],
                'data_fim': ctx['data_fim_str'],
                'linhas_categoria': [],
                'linhas_forma_pagamento': [],
                'linhas_top_clientes': [],
                'chart_categoria_labels_json': '[]',
                'chart_categoria_data_json': '[]',
                'chart_forma_pagamento_labels_json': '[]',
                'chart_forma_pagamento_data_json': '[]',
                'chart_top_clientes_labels_json': '[]',
                'chart_top_clientes_data_json': '[]',
            }
        else:
            visao = visao_financeira_vazia(ctx.get('regime') or 'competencia')

    fin_vis, fat_vis, ana_vis = _abas_dashboard_visiveis()
    from dashboard.analises_montagem import montar_contexto_aba_analises

    analises_ctx: dict = {}
    if aba_ativa == 'analises':
        modelo_codigo = (request.GET.get('modelo') or '').strip().lower()
        try:
            analises_ctx = montar_contexto_aba_analises(
                request,
                empresa.pk,
                ano=ctx['ano_ref'],
                mes=ctx['mes_ref'],
                regime=ctx['regime'],
                modelo_codigo=modelo_codigo or None,
                data_inicio=ctx['data_inicio'],
                data_fim=ctx['data_fim'],
                filtro_intervalo_personalizado=ctx['filtro_intervalo_personalizado'],
            )
        except (ProgrammingError, OperationalError) as exc:
            from SaudeFinanceira.db_schema import capturar_erro_schema

            msg_schema = capturar_erro_schema(exc, contexto='aba Análises')
            logger.exception('Dashboard análises — erro de banco empresa=%s', empresa.pk)
            messages.error(
                request,
                msg_schema
                or 'Erro ao carregar análises. Execute python manage.py migrate no Render.',
            )
            analises_ctx = {
                'modelos_analise': (),
                'modelo_analise': '',
                'modelo_analise_partial': '',
                'url_analise_modelo_base': '?aba=analises&mes=' + ctx['mes_filtro'] + '&modelo=',
            }

    abas_count = sum((fin_vis, fat_vis, ana_vis))
    return render(
        request,
        'dashboard/dashboard_inicio.html',
        {
            'titulo': 'Dashboard',
            'visao': visao,
            'visao_faturamento': visao_faturamento,
            'aba_ativa': aba_ativa,
            'url_aba_financeiro': _url_aba_dashboard(request, 'financeiro'),
            'url_aba_faturamento': _url_aba_dashboard(request, 'faturamento'),
            'url_aba_analises': _url_aba_dashboard(request, 'analises'),
            'aba_analises_visivel': ana_vis,
            'aba_financeiro_visivel': fin_vis,
            'aba_faturamento_visivel': fat_vis,
            'aba_tabs_visiveis': abas_count > 1,
            **analises_ctx,
            **ctx,
        },
    )


def _normalizar_telefone_whatsapp(raw: str) -> str:
    dig = ''.join(c for c in (raw or '') if c.isdigit())
    if len(dig) < 10:
        return ''
    if not dig.startswith('55'):
        dig = '55' + dig
    return dig


def _gerar_bytes_pdf_analises(request, empresa, ano: int, mes: int) -> bytes:
    from dashboard.analises_pdf import html_para_pdf_bytes
    from dashboard.analises_relatorio_apresentacao import montar_html_relatorio_apresentacao

    html = montar_html_relatorio_apresentacao(request, empresa, ano, mes)
    return html_para_pdf_bytes(html, base_url=request.build_absolute_uri('/'))


def _registrar_pdf_analises_sessao(request, empresa_id: int, pdf_bytes: bytes, mes_filtro: str) -> str:
    token = uuid.uuid4().hex
    path = f'analises_apresentacao/{empresa_id}/{token}.pdf'
    default_storage.save(path, ContentFile(pdf_bytes))
    request.session[f'analises_pdf_{token}'] = {
        'empresa_id': empresa_id,
        'path': path,
        'filename': f'analises-faturamento-{mes_filtro}.pdf',
    }
    return token


@login_required
@require_GET
def analises_relatorio_apresentacao(request):
    empresa, ctx = _contexto_dashboard_intervalo(request)
    if not empresa:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('empresa:lista')
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão para esta empresa.')
        return redirect('dashboard:index')

    from dashboard.analises_relatorio_apresentacao import montar_html_relatorio_apresentacao

    html = montar_html_relatorio_apresentacao(
        request, empresa, ctx['ano_ref'], ctx['mes_ref']
    )
    return HttpResponse(html)


@login_required
@require_GET
def analises_relatorio_pdf(request):
    empresa, ctx = _contexto_dashboard_intervalo(request)
    if not empresa:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('empresa:lista')
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão para esta empresa.')
        return redirect('dashboard:index')

    mes_filtro = ctx['mes_filtro']
    try:
        pdf_bytes = _gerar_bytes_pdf_analises(request, empresa, ctx['ano_ref'], ctx['mes_ref'])
    except RuntimeError as exc:
        messages.warning(request, str(exc))
        q = request.GET.urlencode()
        return redirect(f"{reverse('dashboard:analises_relatorio')}?{q}")
    except Exception:
        import logging

        logging.getLogger(__name__).exception('analises_relatorio_pdf')
        messages.error(
            request,
            'Erro ao gerar o PDF. Use «Apresentação» e imprima como PDF, ou tente novamente mais tarde.',
        )
        q = request.GET.urlencode()
        return redirect(f"{reverse('dashboard:analises_relatorio')}?{q}")

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="analises-faturamento-{mes_filtro}.pdf"'
    return response


@login_required
@require_GET
def analises_relatorio_download(request, token):
    meta = request.session.get(f'analises_pdf_{token}')
    if not meta:
        messages.error(request, 'Link expirado ou inválido.')
        return redirect('dashboard:index')
    empresa_id = request.session.get('empresa_id')
    if meta.get('empresa_id') != empresa_id:
        messages.error(request, 'Sem permissão para este arquivo.')
        return redirect('dashboard:index')
    path = meta.get('path') or ''
    if not default_storage.exists(path):
        messages.error(request, 'Arquivo não encontrado.')
        return redirect('dashboard:index')
    filename = meta.get('filename') or 'analises-faturamento.pdf'
    fh = default_storage.open(path, 'rb')
    return FileResponse(fh, as_attachment=True, filename=filename)


@login_required
@require_POST
def analises_relatorio_whatsapp(request):
    empresa, ctx = _contexto_dashboard_intervalo(request)
    if not empresa:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('empresa:lista')
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão para esta empresa.')
        return redirect('dashboard:index')

    telefone = _normalizar_telefone_whatsapp(request.POST.get('telefone', ''))
    if not telefone:
        messages.error(request, 'Informe um número de WhatsApp válido (DDD + número).')
        return redirect(_url_voltar_analises(request, ctx['mes_filtro']))

    mes_filtro = ctx['mes_filtro']
    try:
        pdf_bytes = _gerar_bytes_pdf_analises(request, empresa, ctx['ano_ref'], ctx['mes_ref'])
        token = _registrar_pdf_analises_sessao(request, empresa.pk, pdf_bytes, mes_filtro)
        url_pdf = request.build_absolute_uri(
            reverse('dashboard:analises_relatorio_download', args=[token])
        )
        texto = (
            f'Relatório de análises de faturamento ({mes_filtro}) — {empresa.razao}.\n'
            f'Baixar PDF: {url_pdf}'
        )
    except RuntimeError:
        url_pdf = request.build_absolute_uri(
            f"{reverse('dashboard:analises_relatorio')}?{request.GET.urlencode()}"
        )
        texto = (
            f'Relatório de análises de faturamento ({mes_filtro}) — {empresa.razao}.\n'
            f'Abrir apresentação: {url_pdf}'
        )

    wa_url = f'https://api.whatsapp.com/send?phone={telefone}&text={quote(texto)}'
    return redirect(wa_url)


def _url_voltar_analises(request, mes_filtro: str) -> str:
    q = request.GET.copy()
    q._mutable = True
    q['aba'] = 'analises'
    q['mes'] = mes_filtro
    if not q.get('modelo'):
        q['modelo'] = 'faturamento_convenio'
    return reverse('dashboard:index') + '?' + q.urlencode()


@login_required
def conta_azul_dashboard_por_tipo(request):
    empresa, ctx = _contexto_dashboard_mensal(request)
    if not empresa:
        messages.error(request, 'Selecione uma empresa.')
        return redirect('empresa:lista')

    dados = montar_dashboard_por_tipo(empresa, ctx['primeiro_mes'], ctx['ultimo_mes'])
    return render(
        request,
        'dashboard/conta_azul_por_tipo.html',
        {'dados': dados, 'dashboard_ativo': 'por_tipo', **ctx},
    )


def _parse_periodo_conciliacao(request, hoje: date) -> tuple[date, date]:
    data_de = _parse_data_param(request.GET.get('data_de') or request.POST.get('data_de'), date(hoje.year, hoje.month, 1))
    if hoje.month == 12:
        default_fim = date(hoje.year, 12, 31)
    else:
        default_fim = date(hoje.year, hoje.month + 1, 1) - timedelta(days=1)
    data_ate = _parse_data_param(request.GET.get('data_ate') or request.POST.get('data_ate'), default_fim)
    if data_ate < data_de:
        data_de, data_ate = data_ate, data_de
    return data_de, data_ate


@login_required
def conta_azul_conciliacao(request, pk):
    """Workspace extrato SF × sugestões de títulos com contexto Conta Azul."""
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')

    config = obter_ou_criar_config(empresa)
    hoje = date.today()
    data_de, data_ate = _parse_periodo_conciliacao(request, hoje)
    aba = (request.GET.get('aba') or request.POST.get('aba') or 'pendentes').strip().lower()
    if aba not in ('pendentes', 'conciliados', 'divergencias'):
        aba = 'pendentes'
    tipo_movimento = (request.GET.get('tipo') or request.POST.get('tipo') or 'todos').strip().lower()
    if tipo_movimento not in ('todos', 'recebimentos', 'pagamentos'):
        tipo_movimento = 'todos'

    try:
        conta_id = int(request.GET.get('conta_id') or request.POST.get('conta_id') or 0)
    except (TypeError, ValueError):
        conta_id = 0

    contas = contas_bancarias_conciliacao(empresa)
    conta_sel = None
    if conta_id:
        conta_sel = next((c for c in contas if c.pk == conta_id), None)
    elif contas:
        conta_sel = next((c for c in contas if (c.conta_azul_id or '').strip()), contas[0])
        conta_id = conta_sel.pk if conta_sel else 0

    if request.method == 'POST':
        acao = (request.POST.get('acao') or '').strip()
        if acao == 'sync_periodo':
            if not config.tem_refresh_token():
                messages.error(request, 'Conecte o Conta Azul antes de sincronizar.')
            else:
                opcoes = dict(
                    cadastros=False,
                    receitas=True,
                    despesas=True,
                    transferencias=True,
                    data_de=data_de,
                    data_ate=data_ate,
                )
                _disparar_sync_conta_azul(empresa.pk, opcoes)
                messages.info(
                    request,
                    'Sincronização do período iniciada em segundo plano. '
                    'Atualize a página em 1–2 minutos.',
                )
            from django.urls import reverse

            return redirect(
                reverse('empresa:conta_azul_conciliacao', kwargs={'pk': pk})
                + f'?aba={aba}&conta_id={conta_id}&tipo={tipo_movimento}'
                f'&data_de={data_de.isoformat()}&data_ate={data_ate.isoformat()}'
            )

        if acao == 'conciliar_cartao':
            try:
                lanc_id = int(request.POST.get('lancamento_id') or 0)
            except (TypeError, ValueError):
                lanc_id = 0
            rel_ids = []
            for raw in request.POST.getlist('relatorio_ids'):
                try:
                    rel_ids.append(int(raw))
                except (TypeError, ValueError):
                    continue
            lanc = Lancamento.objects.filter(pk=lanc_id, empresa=empresa).first()
            if not lanc or not rel_ids:
                messages.error(request, 'Selecione lançamento e recebíveis de cartão.')
            else:
                try:
                    n = conciliar_stone_lancamento(lanc, rel_ids, empresa.pk)
                    messages.success(request, f'Conciliação cartão concluída ({n} movimento(s)).')
                except (ValueError, ContaAzulAPIError) as exc:
                    messages.error(request, str(exc))
            from django.urls import reverse

            return redirect(
                reverse('empresa:conta_azul_conciliacao', kwargs={'pk': pk})
                + f'?aba=pendentes&conta_id={conta_id}&tipo={tipo_movimento}'
                f'&data_de={data_de.isoformat()}&data_ate={data_ate.isoformat()}'
            )

    lancamentos = []
    resumo = {'total_pendente': 0, 'qtd_pendentes': 0, 'saldo_conta_azul': 0}
    if aba != 'divergencias':
        lancamentos = montar_fila_lancamentos(
            empresa,
            conta_id=conta_id or None,
            data_de=data_de,
            data_ate=data_ate,
            aba=aba if aba in ('pendentes', 'conciliados') else 'pendentes',
            tipo_movimento=tipo_movimento,
        )
        pend_qs = Lancamento.objects.filter(
            empresa=empresa,
            conciliado=False,
            data__gte=data_de,
            data__lte=data_ate,
        )
        if conta_id:
            pend_qs = pend_qs.filter(conta_id=conta_id)
        resumo = montar_resumo_conta(conta_sel, pendentes_qs=pend_qs)

    lancamento_sel = None
    sugestoes = []
    busca = (request.GET.get('busca') or '').strip()
    try:
        lanc_sel_id = int(request.GET.get('lancamento_id') or 0)
    except (TypeError, ValueError):
        lanc_sel_id = 0
    if lanc_sel_id:
        lancamento_sel = Lancamento.objects.filter(pk=lanc_sel_id, empresa=empresa).select_related('conta').first()
        if lancamento_sel:
            sugestoes = [
                serializar_sugestao(s)
                for s in sugerir_titulos_para_lancamento(
                    lancamento_sel,
                    busca=busca,
                    periodo_de=data_de,
                    periodo_ate=data_ate,
                )
            ]

    divergencias = {'erro': None, 'linhas': [], 'totais': {}}
    if aba == 'divergencias' and config.tem_refresh_token():
        try:
            client = ContaAzulClient.para_empresa(empresa)
            divergencias = montar_divergencias_ca(empresa, client, data_de, data_ate)
        except ContaAzulAPIError as exc:
            divergencias = {'erro': str(exc), 'linhas': [], 'totais': {}}
    elif aba == 'divergencias':
        divergencias = {
            'erro': 'Conta Azul não conectada.',
            'linhas': [],
            'totais': {},
        }

    for lanc in lancamentos:
        lanc.destaque_cartao = lancamento_eh_cartao_destaque(lanc)

    return render(
        request,
        'empresa/conta_azul_conciliacao.html',
        {
            'empresa': empresa,
            'config': config,
            'contas': contas,
            'conta_id': conta_id,
            'conta_sel': conta_sel,
            'data_de': data_de,
            'data_ate': data_ate,
            'data_de_str': data_de.isoformat(),
            'data_ate_str': data_ate.isoformat(),
            'aba': aba,
            'tipo_movimento': tipo_movimento,
            'lancamentos': lancamentos,
            'resumo': resumo,
            'lancamento_sel': lancamento_sel,
            'sugestoes': sugestoes,
            'busca': busca,
            'divergencias': divergencias,
            'descricao': f'Conciliação SF × Conta Azul — {empresa.razao}',
        },
    )


@login_required
def conta_azul_servicos_lista(request, pk):
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')

    config = obter_ou_criar_config(empresa)
    try:
        servicos = ServicoContaAzul.objects.filter(empresa=empresa).order_by('codigo', 'descricao')
        pendentes = servicos.filter(fiscal_pendente_envio=True).count()
    except ProgrammingError:
        logger.exception('ServicoContaAzul indisponível (migração pendente?) empresa=%s', pk)
        messages.error(
            request,
            'Tabela de serviços Conta Azul não está atualizada no servidor. '
            'Aguarde o deploy concluir (migrate) ou contate o administrador.',
        )
        return redirect('empresa:conta_azul_config', pk=pk)

    if request.method == 'POST':
        acao = (request.POST.get('acao') or '').strip()
        if acao == 'importar':
            if not config.tem_refresh_token():
                messages.error(request, 'Conecte o Conta Azul antes de importar serviços.')
            else:
                try:
                    client = ContaAzulClient.para_empresa(empresa)
                    stats = importar_servicos(empresa, client)
                    if stats.get('erro'):
                        messages.error(request, stats['erro'])
                    else:
                        messages.success(
                            request,
                            f"Importação concluída: {stats.get('criados', 0)} criados, "
                            f"{stats.get('atualizados', 0)} atualizados. "
                            'Cadastro (CNAE, Lei 116, serv. municipal) atualizado; '
                            'dados IBS/CBS locais foram preservados.',
                        )
                except ContaAzulAPIError as exc:
                    messages.error(request, str(exc))
            return redirect('empresa:conta_azul_servicos_lista', pk=pk)

        if acao == 'enviar_pendentes':
            if not config.tem_refresh_token():
                messages.error(request, 'Conecte o Conta Azul antes de enviar.')
            else:
                try:
                    client = ContaAzulClient.para_empresa(empresa)
                    stats = enviar_servicos_pendentes(empresa, client)
                    if stats['enviados']:
                        messages.success(request, f"{stats['enviados']} serviço(s) enviado(s) ao Conta Azul.")
                    if stats['erros']:
                        messages.warning(
                            request,
                            f"{stats['erros']} erro(s): " + '; '.join(stats.get('detalhes') or [])[:500],
                        )
                    if not stats['enviados'] and not stats['erros']:
                        messages.info(request, 'Nenhum serviço pendente de envio.')
                except ContaAzulAPIError as exc:
                    messages.error(request, str(exc))
            return redirect('empresa:conta_azul_servicos_lista', pk=pk)

        servico_ids = _parse_servico_ids_post(request)

        if acao == 'replicar':
            try:
                origem_pk = int(request.POST.get('origem_id') or 0)
            except ValueError:
                origem_pk = 0
            origem = ServicoContaAzul.objects.filter(pk=origem_pk, empresa=empresa).first()
            if not origem:
                messages.error(request, 'Selecione o serviço origem (modelo) para replicar.')
            elif not servico_ids:
                messages.error(request, 'Marque ao menos um serviço destino na lista.')
            else:
                try:
                    stats = replicar_fiscal_servicos(empresa, origem, servico_ids)
                    if stats['replicados']:
                        messages.success(
                            request,
                            f"Dados fiscais replicados para {stats['replicados']} serviço(s). "
                            'Marque-os e use "Enviar selecionados" para atualizar o Conta Azul.',
                        )
                    else:
                        messages.info(request, 'Nenhum serviço destino foi atualizado.')
                except ContaAzulAPIError as exc:
                    messages.error(request, str(exc))
            return redirect('empresa:conta_azul_servicos_lista', pk=pk)

        if acao == 'enviar_selecionados':
            if not config.tem_refresh_token():
                messages.error(request, 'Conecte o Conta Azul antes de enviar.')
            elif not servico_ids:
                messages.error(request, 'Marque ao menos um serviço para enviar.')
            else:
                try:
                    client = ContaAzulClient.para_empresa(empresa)
                    stats = enviar_servicos_selecionados(empresa, client, servico_ids)
                    if stats['enviados']:
                        messages.success(
                            request,
                            f"{stats['enviados']} serviço(s) selecionado(s) enviado(s) ao Conta Azul.",
                        )
                    if stats['erros']:
                        messages.warning(
                            request,
                            f"{stats['erros']} erro(s): " + '; '.join(stats.get('detalhes') or [])[:500],
                        )
                    if not stats['enviados'] and not stats['erros']:
                        messages.info(request, 'Nenhum dos serviços selecionados pôde ser enviado.')
                except ContaAzulAPIError as exc:
                    messages.error(request, str(exc))
            return redirect('empresa:conta_azul_servicos_lista', pk=pk)

    origem_id = None
    origem_raw = (request.GET.get('origem') or '').strip()
    if origem_raw.isdigit():
        origem_id = int(origem_raw)

    servicos_com_fiscal = servicos.filter(
        Q(c_class_trib__gt='') | Q(codigo_nbs__gt='') | Q(indicador_operacao__gt='')
    )

    return render(
        request,
        'empresa/conta_azul_servicos_list.html',
        {
            'empresa': empresa,
            'config': config,
            'servicos': servicos,
            'pendentes': pendentes,
            'servicos_com_fiscal': servicos_com_fiscal,
            'origem_id': origem_id,
            'descricao': f'Serviços Conta Azul — {empresa.razao}',
        },
    )


@login_required
def conta_azul_servico_editar(request, pk, servico_pk):
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        messages.error(request, 'Sem permissão.')
        return redirect('empresa:lista')

    servico = get_object_or_404(ServicoContaAzul, pk=servico_pk, empresa=empresa)
    config = obter_ou_criar_config(empresa)

    if request.method == 'POST':
        acao = (request.POST.get('acao') or 'salvar').strip()
        form = ServicoContaAzulFiscalForm(request.POST, instance=servico)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.fiscal_pendente_envio = True
            obj.save()
            if acao == 'enviar':
                if not config.tem_refresh_token():
                    messages.error(request, 'Conecte o Conta Azul antes de enviar.')
                else:
                    try:
                        client = ContaAzulClient.para_empresa(empresa)
                        enviar_fiscal_servico(empresa, client, obj)
                        messages.success(request, 'Dados fiscais enviados ao Conta Azul.')
                        return redirect('empresa:conta_azul_servicos_lista', pk=pk)
                    except ContaAzulAPIError as exc:
                        messages.error(request, str(exc))
            else:
                messages.success(
                    request,
                    'Alterações salvas localmente (pendente de envio). '
                    'Use "Ir replicar para outros serviços" abaixo para copiar em lote.',
                )
                return redirect('empresa:conta_azul_servico_editar', pk=pk, servico_pk=servico_pk)
        else:
            messages.error(request, 'Corrija os erros do formulário.')
    else:
        form = ServicoContaAzulFiscalForm(instance=servico)

    sugestoes = sugestoes_por_lei_116(servico.lei_116)

    return render(
        request,
        'empresa/conta_azul_servico_form.html',
        {
            'empresa': empresa,
            'config': config,
            'servico': servico,
            'form': form,
            'sugestoes_fiscais': sugestoes,
            'catalogo_url': f'/empresa/{empresa.pk}/conta-azul/servicos/catalogo/',
            'descricao': f'Editar serviço — {servico.descricao[:80]}',
        },
    )


@login_required
def conta_azul_catalogo_fiscal(request, pk):
    empresa = get_object_or_404(Empresa, pk=pk)
    if not _empresa_autorizada(request, empresa):
        return JsonResponse({'erro': 'Sem permissão.'}, status=403)

    tipo = (request.GET.get('tipo') or '').strip().lower()
    q = (request.GET.get('q') or '').strip()
    lei_116 = (request.GET.get('lei_116') or '').strip()
    limite = 30
    try:
        limite = min(max(int(request.GET.get('limite') or 30), 5), 100)
    except ValueError:
        limite = 30

    if tipo == 'nbs':
        itens = listar_nbs(q=q, lei_116=lei_116, limite=limite)
    elif tipo in ('indicador', 'indop', 'indicador_operacao'):
        itens = listar_indicador_operacao(q=q, lei_116=lei_116, limite=limite)
    elif tipo in ('cclasstrib', 'classificacao', 'c_class_trib'):
        itens = listar_c_class_trib(q=q, limite=limite)
    elif tipo in ('servico_municipal', 'municipio', 'codigo_servico'):
        itens = listar_codigo_servico_municipal(q=q, lei_116=lei_116, limite=limite)
    else:
        return JsonResponse({'erro': 'Tipo de catálogo inválido.'}, status=400)

    return JsonResponse({'itens': itens})
