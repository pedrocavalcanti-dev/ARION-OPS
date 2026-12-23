"""Factories for configured, secret-safe ServiceUp / OTRS integration clients."""
from __future__ import annotations

import os

from .serviceup import ServiceUpClient
from ..models import Integration
from ..services.errors import (
    IntegrationNotConfigured,
    OTRSCredentialDecryptionError,
    OTRSCredentialMissingError,
)
from ..services.secrets import get_secret_protector

SERVICEUP_CONFIGURATION_NOTICE = "ServiceUp (CMDB / OTRS) não configurado ou desabilitado neste ambiente."
OTRS_CONFIGURATION_NOTICE = "OTRS não configurado ou desabilitado neste ambiente."


def legacy_sql_rollback_enabled() -> bool:
    """Explicit opt-in rollback flag; NEVER automatic on API failure."""
    return os.getenv("ARION_OTRS_LEGACY_SQL_ROLLBACK", "").strip().lower() in {"1", "true", "yes"}


def normalize_serviceup_config(config) -> dict:
    """Normalize persisted ServiceUp GenericInterface configuration."""
    raw = config if isinstance(config, dict) else {}
    timeout = raw.get("timeout", 20)
    batch_size = raw.get("batch_size", 50)
    otrs_batch_size = raw.get("otrs_batch_size", 50)
    otrs_history_batch_size = raw.get("otrs_history_batch_size", 30)
    verify_tls = raw.get("verify_tls", True)
    return {
        "base_url": "" if raw.get("base_url") is None else str(raw.get("base_url")).strip().rstrip("/"),
        "timeout": 20 if timeout in (None, "") else max(1, min(int(timeout), 60)),
        "verify_tls": True if verify_tls is None else bool(verify_tls),
        "batch_size": 50 if batch_size in (None, "") else max(1, min(int(batch_size), 100)),
        "otrs_batch_size": 50 if otrs_batch_size in (None, "") else max(1, min(int(otrs_batch_size), 100)),
        "otrs_history_batch_size": 30 if otrs_history_batch_size in (None, "") else max(1, min(int(otrs_history_batch_size), 50)),
    }


def resolve_serviceup_integration(integration=None):
    """Resolve the canonical ServiceUp integration holding URL + protected credentials.

    The unified ServiceUp configuration lives on Integration(key='cmdb') so
    existing DPAPI credentials are reused seamlessly without duplication.
    """
    if integration is not None:
        cfg = integration.config if isinstance(integration.config, dict) else {}
        if cfg.get("base_url"):
            return integration
    canonical = Integration.objects.filter(key=Integration.Key.CMDB).first()
    if canonical is not None:
        return canonical
    return integration


def serviceup_configuration_notice(integration=None) -> str:
    """Return an operator-facing notice when the unified ServiceUp client cannot run."""
    target = resolve_serviceup_integration(integration)
    if not target or not target.enabled:
        return SERVICEUP_CONFIGURATION_NOTICE
    config = normalize_serviceup_config(target.config)
    if not config["base_url"] or not target.username or not target.secret_ciphertext:
        return SERVICEUP_CONFIGURATION_NOTICE
    return ""


def otrs_configuration_notice(integration=None) -> str:
    """Return the operator-facing notice when a read-only OTRS job cannot run.

    Uses the unified ServiceUp HTTPS configuration. If an OTRS integration row
    exists and was explicitly disabled, respect that state as well.
    """
    if integration is not None and not integration.enabled:
        return OTRS_CONFIGURATION_NOTICE
    target = resolve_serviceup_integration(integration)
    if not target or not target.enabled:
        return OTRS_CONFIGURATION_NOTICE
    config = normalize_serviceup_config(target.config)
    if not config["base_url"] or not target.username or not target.secret_ciphertext:
        return OTRS_CONFIGURATION_NOTICE
    return ""


def configured_serviceup_client(integration=None, *, opener=None, timeout=None) -> ServiceUpClient:
    """Build the unified ServiceUp / OTRS GenericInterface read-only client."""
    target = resolve_serviceup_integration(integration)
    if target is None:
        raise IntegrationNotConfigured()
    if not target.username or not target.secret_ciphertext:
        raise OTRSCredentialMissingError()
    try:
        password = get_secret_protector().unprotect(target.secret_ciphertext)
    except Exception:
        raise OTRSCredentialDecryptionError() from None
    normalized = normalize_serviceup_config(target.config)
    if not normalized["base_url"]:
        raise IntegrationNotConfigured()
    return ServiceUpClient(
        base_url=normalized["base_url"],
        username=target.username,
        password=password,
        timeout=timeout if timeout is not None else normalized["timeout"],
        verify_tls=normalized["verify_tls"],
        batch_size=normalized["batch_size"],
        otrs_batch_size=normalized["otrs_batch_size"],
        otrs_history_batch_size=normalized["otrs_history_batch_size"],
        opener=opener,
    )


def configured_cmdb_client(integration=None, *, opener=None) -> ServiceUpClient:
    """Build the unified ServiceUp client for CMDB operations."""
    return configured_serviceup_client(integration, opener=opener)


def configured_otrs_client(integration=None, *, opener=None, timeout=None) -> ServiceUpClient:
    """Build the unified ServiceUp client for OTRS API read-only operations.

    Does not open remote MySQL connections. No automatic fallback to legacy SQL
    occurs when the API fails.
    """
    return configured_serviceup_client(integration, opener=opener, timeout=timeout)
