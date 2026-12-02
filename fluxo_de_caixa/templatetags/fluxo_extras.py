from django import template
from django.urls import reverse

from fluxo_de_caixa.services.lancamentos_celula import TIPO_BLOCO

register = template.Library()


@register.simple_tag
def url_lancamentos_fluxo(ano, mes, categoria_id, bloco):
    base = reverse('fluxo_de_caixa:lancamentos_celula')
    return f'{base}?ano={ano}&mes={mes}&categoria_id={categoria_id}&bloco={bloco}'


@register.filter
def bloco_fluxo_tipo_categoria(tipo: str) -> str:
    return TIPO_BLOCO.get((tipo or '').strip().upper(), 'despesa')


@register.filter
def fluxo_item(seq, i):
    try:
        return seq[int(i) - 1]
    except (IndexError, TypeError, ValueError):
        return None