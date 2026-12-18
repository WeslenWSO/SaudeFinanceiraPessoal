from django import forms
from django.contrib.auth.models import User

from .models import Funcionario

_TIME = {'class': 'form-control form-control-sm text-center', 'type': 'time'}


class FuncionarioForm(forms.ModelForm):
    class Meta:
        model = Funcionario
        fields = ['nome', 'setor', 'cargo', 'telefone', 'usuario', 'ativo']
        widgets = {
            'nome': forms.TextInput(attrs={'class': 'form-control'}),
            'setor': forms.TextInput(attrs={'class': 'form-control', 'style': 'text-transform:uppercase'}),
            'cargo': forms.TextInput(attrs={'class': 'form-control'}),
            'telefone': forms.TextInput(attrs={'class': 'form-control'}),
            'usuario': forms.Select(attrs={'class': 'form-select'}),
            'ativo': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['usuario'].queryset = User.objects.filter(is_active=True).order_by('username')
        self.fields['usuario'].label_from_instance = (
            lambda u: f'{u.get_full_name()} ({u.username})' if u.get_full_name() else u.username
        )

    def clean_setor(self):
        return (self.cleaned_data.get('setor') or '').strip().upper()


class JornadaDiaForm(forms.Form):
    """Uma coluna (dia da semana) da grade de horários."""

    local = forms.CharField(
        required=False, max_length=80,
        widget=forms.TextInput(attrs={
            'class': 'form-control form-control-sm text-center', 'list': 'locais-escala',
            'style': 'text-transform:uppercase', 'placeholder': 'Local',
        }),
    )
    entrada = forms.TimeField(required=False, widget=forms.TimeInput(attrs=_TIME, format='%H:%M'))
    saida_intervalo = forms.TimeField(required=False, widget=forms.TimeInput(attrs=_TIME, format='%H:%M'))
    retorno_intervalo = forms.TimeField(required=False, widget=forms.TimeInput(attrs=_TIME, format='%H:%M'))
    saida = forms.TimeField(required=False, widget=forms.TimeInput(attrs=_TIME, format='%H:%M'))

    def clean_local(self):
        return (self.cleaned_data.get('local') or '').strip().upper()

    def clean(self):
        c = super().clean()
        e, si, ri, s = c.get('entrada'), c.get('saida_intervalo'), c.get('retorno_intervalo'), c.get('saida')
        if any([e, si, ri, s]):
            if not e or not s:
                raise forms.ValidationError('Informe pelo menos entrada e saída.')
            if bool(si) != bool(ri):
                raise forms.ValidationError('Informe saída e retorno do intervalo juntos.')
        return c
