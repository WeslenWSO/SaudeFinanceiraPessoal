"""Exige login em todo o sistema: tela nova já nasce protegida, sem depender de @login_required."""
from django.contrib.auth.views import redirect_to_login

# Únicos endereços abertos sem login.
ROTAS_PUBLICAS = {
    'accounts:login',
    'accounts:logout',
    'accounts_login_redirect',
}
# Módulos com autenticação própria: admin do Django (login dele) e API de preços (chave).
NAMESPACES_PUBLICOS = {'admin', 'api_precos'}


class ExigeLoginMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.user.is_authenticated:
            return None
        rota = request.resolver_match
        if rota.view_name in ROTAS_PUBLICAS:
            return None
        if rota.namespaces and rota.namespaces[0] in NAMESPACES_PUBLICOS:
            return None
        # Arquivos estáticos servidos pelo Django só existem com DEBUG ligado (uso local).
        if request.path == '/favicon.ico' or getattr(view_func, '__module__', '') == 'django.contrib.staticfiles.views':
            return None
        return redirect_to_login(request.get_full_path())
