"""Permissões da escala: gestor (menu «escala») e funcionário (menu «minha_escala»)."""
from __future__ import annotations

CODIGO_MENU_ESCALA = 'escala'
CODIGO_MENU_MINHA_ESCALA = 'minha_escala'


def usuario_gestor_escala(user) -> bool:
    from usuario.menu import usuario_pode_menu

    return usuario_pode_menu(user, CODIGO_MENU_ESCALA)
