"""Configuration, credential vault access, and client factory for Claro PBroker."""

from __future__ import annotations

import os
from typing import Any

from django.conf import settings

from aplicativos.integracoes.models import Integration
from aplicativos.integracoes.services.errors import IntegrationNotConfigured
from aplicativos.integracoes.services.secrets import get_secret_protector

from ..clients.claro_portal import (
    ClaroPortalClient,
    DEFAULT_API_BASE_URL,
    DEFAULT_LOGIN_URL,
    DEFAULT_PORTAL_URL,
    SimulatedClaroPortalClient,
)
from .normalization import ensure_default_aliases_and_email_configs

CLARO_PBROKER_INTEGRATION_DEFAULTS = {
    "name": "Claro PBroker",
    "kind": "Portal externo · automação",
    "enabled": False,
}

DEFAULT_CONFIG: dict[str, Any] = {
    "portal_url": DEFAULT_PORTAL_URL,
    "login_url": DEFAULT_LOGIN_URL,
    "api_base_url": DEFAULT_API_BASE_URL,
    "collect_interval_seconds": 60,
    "timeout_seconds": 30,
    "max_retries": 3,
    "backoff_base_minutes": 2,
    "max_concurrency": 1,
    "otrs_window_minutes": 30,
    "operation_mode": "manual",        # manual | automatic
    "simulation_mode": True,           # Safe default: no real external portal/email actions
    "allow_real_external": False,      # Explicit double-lock for real external actions
    "paused": False,                   # Stops new executions without disabling other ARION services
    "require_confirmation_diversos": True,
    "email_provider": "simulated",     # simulated | smtp_custom | brevo_smtp
    "email_from": "",
    "email_sender_hint": "arion",
    "smtp_host": "",
    "smtp_port": 587,
    "smtp_use_tls": True,
    "smtp_username": "",
    "closed_monitor_enabled": True,
    "closed_monitor_interval_seconds": 120,
    "closed_monitor_pages_per_cycle": 2,
    "closed_monitor_active_probe_limit": 25,
}


def get_claro_pbroker_integration() -> Integration:
    integration, _ = Integration.objects.get_or_create(
        key=Integration.Key.CLARO_PBROKER,
        defaults={
            **CLARO_PBROKER_INTEGRATION_DEFAULTS,
            "config": dict(DEFAULT_CONFIG),
        },
    )
    ensure_default_aliases_and_email_configs()
    return integration


def effective_claro_pbroker_config(integration: Integration | None = None) -> dict[str, Any]:
    target = integration or get_claro_pbroker_integration()
    raw = target.config if isinstance(target.config, dict) else {}
    merged = {**DEFAULT_CONFIG, **raw}
    merged["collect_interval_seconds"] = max(30, min(int(merged.get("collect_interval_seconds") or 60), 3600))
    merged["timeout_seconds"] = max(5, min(int(merged.get("timeout_seconds") or 30), 120))
    merged["max_retries"] = max(1, min(int(merged.get("max_retries") or 3), 10))
    merged["backoff_base_minutes"] = max(1, min(int(merged.get("backoff_base_minutes") or 2), 60))
    merged["max_concurrency"] = max(1, min(int(merged.get("max_concurrency") or 1), 3))
    merged["otrs_window_minutes"] = max(5, min(int(merged.get("otrs_window_minutes") or 30), 240))
    merged["operation_mode"] = "automatic" if str(merged.get("operation_mode") or "").strip().casefold() == "automatic" else "manual"
    merged["simulation_mode"] = bool(merged.get("simulation_mode", True))
    merged["allow_real_external"] = bool(merged.get("allow_real_external", False))
    merged["paused"] = bool(merged.get("paused", False))
    merged["require_confirmation_diversos"] = bool(merged.get("require_confirmation_diversos", True))
    provider = str(merged.get("email_provider") or "simulated").strip().casefold()
    if provider not in {"simulated", "smtp_custom", "brevo_smtp"}:
        provider = "simulated"
    merged["email_provider"] = provider
    merged["closed_monitor_enabled"] = bool(merged.get("closed_monitor_enabled", True))
    merged["closed_monitor_interval_seconds"] = max(
        60, min(int(merged.get("closed_monitor_interval_seconds") or 120), 3600)
    )
    merged["closed_monitor_pages_per_cycle"] = max(
        1, min(int(merged.get("closed_monitor_pages_per_cycle") or 2), 10)
    )
    merged["closed_monitor_active_probe_limit"] = max(
        0, min(int(merged.get("closed_monitor_active_probe_limit", 25) or 0), 60)
    )
    return merged


def is_real_collection_allowed(integration: Integration | None = None) -> bool:
    """Allow read-only Portal Claro login & REC collection when enabled outside simulation."""
    target = integration or get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(target)
    return bool(target.enabled and not cfg["simulation_mode"] and target.credentials_configured)


def is_real_external_allowed(integration: Integration | None = None) -> bool:
    target = integration or get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(target)
    if not target.enabled or cfg["simulation_mode"] or not cfg["allow_real_external"]:
        return False
    return True


def build_claro_portal_client(
    integration: Integration | None = None,
    *,
    client_override=None,
) -> ClaroPortalClient:
    if client_override is not None:
        return client_override
    target = integration or get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(target)
    if cfg["simulation_mode"]:
        return SimulatedClaroPortalClient()
    if not target.credentials_configured:
        raise IntegrationNotConfigured(
            safe_message="Configure usuário e senha protegidos do Portal Claro antes de executar fora do modo de simulação."
        )
    password = get_secret_protector().unprotect(target.secret_ciphertext)
    return ClaroPortalClient(
        username=target.username,
        password=password,
        api_base_url=cfg["api_base_url"],
        portal_url=cfg["portal_url"],
        login_url=cfg["login_url"],
        timeout_seconds=cfg["timeout_seconds"],
        max_retries=min(cfg["max_retries"], 3),
        allow_real_external=is_real_external_allowed(target),
        allow_real_read=is_real_collection_allowed(target),
    )


def custom_smtp_password_configured() -> bool:
    return bool(str(os.getenv("CLARO_PBROKER_SMTP_PASSWORD", "") or "").strip())


def get_custom_smtp_password() -> str:
    return str(os.getenv("CLARO_PBROKER_SMTP_PASSWORD", "") or "")


def claro_pbroker_env_notice() -> str:
    if not getattr(settings, "ARION_PRODUCTION", False):
        return "Ambiente DEV: modo manual e aprovações individuais preservados; envios reais e registros externos exigem autorização explícita."
    return ""
