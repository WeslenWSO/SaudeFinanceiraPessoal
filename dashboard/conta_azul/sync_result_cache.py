"""Resultado da sync Conta Azul em background → mensagem na próxima visita (cache)."""

from __future__ import annotations

from django.core.cache import cache

_SYNC_MSG_TTL = 3600


def chave_mensagem_sync(empresa_id: int) -> str:
    return f'conta_azul_sync_msg_{int(empresa_id)}'


def gravar_mensagem_sync(empresa_id: int, nivel: str, texto: str) -> None:
    if not texto:
        return
    payload = {'nivel': nivel or 'info', 'texto': texto}
    cache.set(chave_mensagem_sync(empresa_id), payload, _SYNC_MSG_TTL)
    try:
        from django.utils import timezone

        from dashboard.models import ContaAzulConfig

        ContaAzulConfig.objects.filter(empresa_id=empresa_id).update(
            sync_msg_nivel=payload['nivel'],
            sync_msg_texto=str(texto)[:8000],
            sync_msg_em=timezone.now(),
        )
    except Exception:
        pass


def consumir_mensagem_sync(empresa_id: int) -> dict | None:
    chave = chave_mensagem_sync(empresa_id)
    payload = cache.get(chave)
    if payload:
        cache.delete(chave)
        return payload
    try:
        from dashboard.models import ContaAzulConfig

        cfg = ContaAzulConfig.objects.filter(empresa_id=empresa_id).first()
        if cfg and (cfg.sync_msg_texto or '').strip():
            texto = cfg.sync_msg_texto.strip()
            nivel = (cfg.sync_msg_nivel or 'info').strip() or 'info'
            ContaAzulConfig.objects.filter(pk=cfg.pk).update(
                sync_msg_nivel='',
                sync_msg_texto='',
                sync_msg_em=None,
            )
            return {'nivel': nivel, 'texto': texto}
    except Exception:
        pass
    return None


def aplicar_mensagem_sync_cache(request, empresa_id: int) -> None:
    """Exibe mensagem Django messages se a sync em background terminou."""
    from django.contrib import messages

    payload = consumir_mensagem_sync(empresa_id)
    if not payload:
        return
    texto = (payload.get('texto') or '').strip()
    if not texto:
        return
    nivel = payload.get('nivel') or 'info'
    getattr(messages, nivel, messages.info)(request, texto)
