"""Canonical client/project normalization and Data Scope helpers for Claro PBroker."""

from django.db.models import Q

from aplicativos.configuracoes.data_scope import DataScopeService
from aplicativos.configuracoes.models import GroupDataScope
from aplicativos.integracoes.services.project_names import (
    canonical_project_name,
    display_project_name,
    project_comparison_key,
)

from ..models import (
    ClaroPBrokerEmailConfig,
    ClaroPBrokerProject,
    ClaroPBrokerProjectAlias,
    ClaroPBrokerRecord,
)


CLARO_OPERATOR_NAME = "CLARO"

PROJECT_CODE_TO_CANONICAL = {
    ClaroPBrokerProject.CORREIOS: "Correios",
    ClaroPBrokerProject.CAIXA: "Caixa Econômica",
    ClaroPBrokerProject.BB: "Banco do Brasil",
    ClaroPBrokerProject.CARREFOUR: "Carrefour",
    ClaroPBrokerProject.DIVERSOS: "Diversos",
}

PROJECT_CODE_TO_EMAIL_HEADER = {
    ClaroPBrokerProject.BB: ("PROJETO BANCO DO BRASIL", "bb"),
    ClaroPBrokerProject.CAIXA: ("PROJETO CAIXA ECONÔMICA FEDERAL", "caixa"),
    ClaroPBrokerProject.CORREIOS: ("PROJETO CORREIOS (ECT)", "correios"),
    ClaroPBrokerProject.CARREFOUR: ("PROJETO CARREFOUR", "carrefour"),
    ClaroPBrokerProject.DIVERSOS: ("PROJETO DIVERSOS / TRIAGEM", "diversos"),
}

DEFAULT_CLIENT_ALIASES = (
    ("ECT", ClaroPBrokerProject.CORREIOS, "Correios", False),
    ("CORREIOS", ClaroPBrokerProject.CORREIOS, "Correios", False),
    ("CEF", ClaroPBrokerProject.CAIXA, "Caixa Econômica", False),
    ("CAIXA", ClaroPBrokerProject.CAIXA, "Caixa Econômica", False),
    ("CAIXA ECONOMICA", ClaroPBrokerProject.CAIXA, "Caixa Econômica", False),
    ("CAIXA ECONOMICA FEDERAL", ClaroPBrokerProject.CAIXA, "Caixa Econômica", False),
    ("BCO BRASIL", ClaroPBrokerProject.BB, "Banco do Brasil", False),
    ("BANCO DO BRASIL", ClaroPBrokerProject.BB, "Banco do Brasil", False),
    ("BB", ClaroPBrokerProject.BB, "Banco do Brasil", False),
    ("CARREFOUR", ClaroPBrokerProject.CARREFOUR, "Carrefour", False),
    ("BANCO CSF", ClaroPBrokerProject.CARREFOUR, "Carrefour", False),
)


def normalize_claro_client(client_raw: str) -> str:
    return project_comparison_key(client_raw)


def canonical_name_for_project_code(project_code: str) -> str:
    code = str(project_code or "").strip().upper()
    if code in PROJECT_CODE_TO_CANONICAL:
        return PROJECT_CODE_TO_CANONICAL[code]
    display = display_project_name(canonical_project_name(code))
    return display or "Diversos"


DEFAULT_PBROKER_RECIPIENT = "atendimento@grupoarion.com.br"
DEFAULT_PBROKER_CC = "nocatacado@grupoarion.com.br"


def ensure_default_aliases_and_email_configs():
    """Idempotently seed standard Claro client aliases and default operational email routing."""
    for client_key, code, canonical, requires_conf in DEFAULT_CLIENT_ALIASES:
        ClaroPBrokerProjectAlias.objects.get_or_create(
            client_normalized=client_key,
            defaults={
                "project_code": code,
                "canonical_project": canonical,
                "requires_confirmation": requires_conf,
                "active": True,
            },
        )
    for code, canonical in PROJECT_CODE_TO_CANONICAL.items():
        ClaroPBrokerEmailConfig.objects.get_or_create(
            project_code=code,
            defaults={
                "canonical_project": canonical,
                "recipients": DEFAULT_PBROKER_RECIPIENT,
                "cc": DEFAULT_PBROKER_CC,
                "active": True,
                "auto_send_enabled": True,
            },
        )


def resolve_project_for_client(client_raw: str) -> dict:
    """Resolve raw Claro client name to (project_code, canonical_project, requires_confirmation)."""
    normalized = normalize_claro_client(client_raw)
    if normalized:
        alias = ClaroPBrokerProjectAlias.objects.filter(
            client_normalized=normalized,
            active=True,
        ).first()
        if alias:
            return {
                "project_code": alias.project_code,
                "canonical_project": alias.canonical_project,
                "requires_confirmation": alias.requires_confirmation,
                "matched_alias": alias.client_normalized,
            }
        for key, code, canonical, req_conf in DEFAULT_CLIENT_ALIASES:
            if normalized == key:
                return {
                    "project_code": code,
                    "canonical_project": canonical,
                    "requires_confirmation": req_conf,
                    "matched_alias": key,
                }
        # Reutiliza a normalização global do ARION OPS quando reconhecer um alias conhecido
        global_canonical = canonical_project_name(client_raw)
        global_key = project_comparison_key(global_canonical)
        for key, code, canonical, req_conf in DEFAULT_CLIENT_ALIASES:
            if global_key == key:
                return {
                    "project_code": code,
                    "canonical_project": canonical,
                    "requires_confirmation": req_conf,
                    "matched_alias": key,
                }
    return {
        "project_code": ClaroPBrokerProject.DIVERSOS,
        "canonical_project": "Diversos",
        "requires_confirmation": True,
        "matched_alias": "",
    }


def scope_pbroker_queryset(user, queryset=None):
    """Apply backend Data Scope (Operadora=CLARO intersected with allowed Projects).

    Superusers and GroupDataScope.Mode.ALL receive full access.
    CUSTOM groups require CLARO in allowed_operators AND matching canonical project.
    """
    qs = queryset if queryset is not None else ClaroPBrokerRecord.objects.all()
    if not user or not user.is_authenticated:
        return qs.none()
    if user.is_superuser:
        return qs
    scopes = DataScopeService._scopes_for_user(user)
    if not scopes:
        return qs.none()

    for scope in scopes:
        if scope.mode != GroupDataScope.Mode.CUSTOM:
            continue
        allowed_op_keys = {
            project_comparison_key(name)
            for name in scope.allowed_operators.values_list("name", flat=True)
        }
        if CLARO_OPERATOR_NAME not in allowed_op_keys:
            return qs.none()

        allowed_project_names = list(scope.allowed_projects.values_list("name", flat=True))
        if not allowed_project_names:
            return qs.none()

        allowed_keys = {
            project_comparison_key(canonical_project_name(name))
            for name in allowed_project_names
        }
        allowed_keys.update(project_comparison_key(name) for name in allowed_project_names)

        matching_codes = set()
        for code, canonical in PROJECT_CODE_TO_CANONICAL.items():
            if (
                project_comparison_key(canonical) in allowed_keys
                or project_comparison_key(code) in allowed_keys
            ):
                matching_codes.add(code)

        project_q = Q(pk__in=[])
        for name in allowed_project_names:
            project_q |= Q(canonical_project__iexact=name)
        if matching_codes:
            project_q |= Q(project_code__in=matching_codes)
        qs = qs.filter(operator_name__iexact=CLARO_OPERATOR_NAME).filter(project_q)

    return qs
