"""Forms for Claro PBroker Integration Center and operational actions."""

from __future__ import annotations

from urllib.parse import urlsplit

from django import forms
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

from .models import ClaroPBrokerEmailDispatch, ClaroPBrokerProject


class ClaroPBrokerConfigurationForm(forms.Form):
    enabled = forms.BooleanField(
        label="Habilitar integração Claro PBroker",
        required=False,
        help_text="Permanece desabilitada por padrão até homologação autorizada.",
    )
    simulation_mode = forms.BooleanField(
        label="Modo de simulação (sem chamadas externas ou e-mails reais)",
        required=False,
        initial=True,
        help_text="Quando ativo, usa cliente simulado e backend de e-mail local seguro.",
    )
    allow_real_external = forms.BooleanField(
        label="Autorizar operações externas reais (Portal Claro / SMTP)",
        required=False,
        initial=False,
        help_text="Trava adicional de segurança. Exige integração habilitada e modo de simulação desligado.",
    )
    operation_mode = forms.ChoiceField(
        label="Modo operacional",
        choices=(
            ("manual", "Manual (exige aprovação humana antes de enviar e-mail)"),
            ("automatic", "Automático (envia e-mails de projetos autorizados pelo Worker)"),
        ),
        initial="manual",
    )
    require_confirmation_diversos = forms.BooleanField(
        label="Exigir confirmação humana para clientes não mapeados (Diversos)",
        required=False,
        initial=True,
    )
    portal_url = forms.URLField(
        label="URL do Portal Claro",
        max_length=400,
        initial="https://nocclaro.com.br/pbroker/#/",
    )
    login_url = forms.URLField(
        label="URL de login (SPA)",
        max_length=400,
        initial="https://nocclaro.com.br/pbroker/#/login",
    )
    api_base_url = forms.URLField(
        label="URL base da API Claro",
        max_length=400,
        initial="https://nocclaro.com.br/Webservice/pbrokerApi/api",
    )
    username = forms.CharField(label="Usuário do Portal Claro", max_length=255, required=False)
    password = forms.CharField(
        label="Senha do Portal Claro",
        max_length=512,
        required=False,
        strip=False,
        widget=forms.PasswordInput(render_value=False, attrs={"autocomplete": "new-password"}),
    )
    collect_interval_seconds = forms.IntegerField(
        label="Intervalo de coleta (segundos)",
        min_value=30,
        max_value=3600,
        initial=60,
    )
    closed_monitor_enabled = forms.BooleanField(
        label="Monitoramento de encerramentos na Claro (Ativo/Inativo)",
        required=False,
        initial=True,
        help_text="Sincroniza somente leitura o endpoint de RECs encerradas e alerta quando o chamado OTRS ainda estiver aberto.",
    )
    closed_monitor_interval_seconds = forms.IntegerField(
        label="Intervalo de sincronização de encerramentos (segundos)",
        min_value=60,
        max_value=3600,
        initial=120,
        required=False,
        help_text="Recomendado 120s para equilibrar rapidez do alerta e cota compartilhada da API Claro.",
    )
    timeout_seconds = forms.IntegerField(
        label="Timeout HTTP / Playwright (segundos)",
        min_value=5,
        max_value=120,
        initial=30,
    )
    max_retries = forms.IntegerField(
        label="Máximo de tentativas recuperáveis",
        min_value=1,
        max_value=10,
        initial=3,
    )
    backoff_base_minutes = forms.IntegerField(
        label="Backoff base (minutos)",
        min_value=1,
        max_value=60,
        initial=2,
    )
    max_concurrency = forms.IntegerField(
        label="Limite de concorrência",
        min_value=1,
        max_value=3,
        initial=1,
        help_text="Recomendado 1 para evitar invalidação de sessão simultânea no Portal Claro.",
    )
    otrs_window_minutes = forms.IntegerField(
        label="Janela de busca OTRS (minutos)",
        min_value=5,
        max_value=240,
        initial=30,
    )
    email_provider = forms.ChoiceField(
        label="Provedor de e-mail",
        choices=ClaroPBrokerEmailDispatch.ProviderMode.choices,
        initial=ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED,
        help_text="Em DEV use Simulado. Em produção valide se a caixa monitorada do OTRS exige SMTP dedicado ou Brevo SMTP.",
    )
    email_from = forms.EmailField(
        label="Remetente de e-mail (From)",
        max_length=254,
        required=False,
    )
    email_sender_hint = forms.CharField(
        label="Identificador do remetente na correlação OTRS",
        max_length=120,
        required=False,
        initial="arion",
    )
    smtp_host = forms.CharField(label="Host SMTP dedicado (opcional)", max_length=255, required=False)
    smtp_port = forms.IntegerField(label="Porta SMTP dedicada", min_value=1, max_value=65535, initial=587, required=False)
    smtp_use_tls = forms.BooleanField(label="Usar STARTTLS no SMTP dedicado", required=False, initial=True)
    smtp_username = forms.CharField(label="Usuário SMTP dedicado", max_length=255, required=False)

    def _validate_https(self, field_name: str):
        value = str(self.cleaned_data.get(field_name) or "").strip()
        parsed = urlsplit(value)
        if parsed.scheme.casefold() != "https" or not parsed.hostname:
            raise ValidationError("A URL deve utilizar HTTPS válido.")
        return value

    def clean_portal_url(self):
        return self._validate_https("portal_url")

    def clean_login_url(self):
        return self._validate_https("login_url")

    def clean_api_base_url(self):
        return self._validate_https("api_base_url").rstrip("/")

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("allow_real_external") and cleaned.get("simulation_mode"):
            self.add_error(
                "allow_real_external",
                "Desative o modo de simulação antes de autorizar operações externas reais.",
            )
        if cleaned.get("allow_real_external") and not cleaned.get("enabled"):
            self.add_error(
                "allow_real_external",
                "Habilite a integração antes de autorizar operações externas reais.",
            )
        cleaned["smtp_port"] = cleaned.get("smtp_port") or 587
        cleaned["closed_monitor_interval_seconds"] = cleaned.get("closed_monitor_interval_seconds") or 120
        return cleaned


class ClaroPBrokerProjectEmailForm(forms.Form):
    project_code = forms.ChoiceField(choices=ClaroPBrokerProject.choices, widget=forms.HiddenInput())
    recipients = forms.CharField(
        label="Destinatários (Para)",
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "fila-projeto@empresa.com.br, noc@empresa.com.br"}),
    )
    cc = forms.CharField(
        label="Cópia (CC)",
        required=False,
        widget=forms.TextInput(attrs={"placeholder": "Opcional · separe por vírgula"}),
    )
    active = forms.BooleanField(label="Ativo", required=False)
    auto_send_enabled = forms.BooleanField(label="Envio automático", required=False)

    @staticmethod
    def _clean_csv_emails(raw: str) -> str:
        items = [part.strip() for part in str(raw or "").split(",") if part.strip()]
        for addr in items:
            validate_email(addr)
        return ", ".join(dict.fromkeys(items))

    def clean_recipients(self):
        return self._clean_csv_emails(self.cleaned_data.get("recipients", ""))

    def clean_cc(self):
        return self._clean_csv_emails(self.cleaned_data.get("cc", ""))


class ClaroPBrokerClassifyForm(forms.Form):
    project_code = forms.ChoiceField(label="Projeto", choices=ClaroPBrokerProject.choices)
    justification = forms.CharField(label="Observação", max_length=400, required=False)


class ClaroPBrokerManualTicketForm(forms.Form):
    ticket_number = forms.CharField(
        label="Ticket# OTRS",
        max_length=40,
        help_text="Informe o número exato do chamado OTRS para reconciliação.",
    )
    justification = forms.CharField(label="Justificativa", max_length=400, required=False)

    def clean_ticket_number(self):
        val = str(self.cleaned_data.get("ticket_number") or "").strip()
        if not val.isdigit() or len(val) < 6:
            raise ValidationError("Informe um número de Ticket OTRS válido (somente dígitos).")
        return val


class ClaroPBrokerDiscardForm(forms.Form):
    reason = forms.CharField(
        label="Justificativa obrigatória",
        min_length=5,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 2, "placeholder": "Explique o motivo do cancelamento ou descarte auditado."}),
    )


class ClaroPBrokerResendEmailForm(forms.Form):
    justification = forms.CharField(
        label="Justificativa obrigatória do reenvio",
        min_length=5,
        max_length=500,
        widget=forms.Textarea(
            attrs={
                "rows": 2,
                "placeholder": "Informe o motivo operacional auditado do reenvio (ex.: ausência confirmada no OTRS após janela).",
            }
        ),
    )
