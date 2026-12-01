"""Job de sync Conta Azul (opções em JSON) — usado pelo subprocess no Render."""

import json
from datetime import date
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from dashboard.conta_azul.disparar_sync import executar_sync_conta_azul


class Command(BaseCommand):
    help = 'Executa sincronização Conta Azul com opções JSON (background no Render).'

    def add_arguments(self, parser):
        parser.add_argument('--empresa-id', type=int, required=True)
        parser.add_argument('--opcoes-json', type=str, required=True, help='Caminho do arquivo JSON')

    def handle(self, *args, **options):
        path = Path(options['opcoes_json'])
        if not path.is_file():
            raise CommandError(f'Arquivo de opções não encontrado: {path}')
        try:
            bruto = json.loads(path.read_text(encoding='utf-8'))
        except json.JSONDecodeError as exc:
            raise CommandError(f'JSON inválido: {exc}') from exc
        opcoes: dict = {}
        for chave, val in bruto.items():
            if chave in ('data_de', 'data_ate') and val:
                opcoes[chave] = date.fromisoformat(str(val))
            else:
                opcoes[chave] = val
        executar_sync_conta_azul(int(options['empresa_id']), opcoes)
        self.stdout.write(self.style.SUCCESS('Sync Conta Azul job concluído.'))