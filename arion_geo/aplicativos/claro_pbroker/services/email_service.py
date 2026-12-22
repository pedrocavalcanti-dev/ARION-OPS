"""Solicitation email rendering, preview, and idempotent dispatch for Claro PBroker.

Important operational notes:
- No personal fallback email is ever hardcoded.
- DEV and simulation mode always use a safe simulated backend with zero real recipients.
- Indeterminate send failures never auto-resend; they require human reconciliation.
- Supports dedicated SMTP (preserving legacy OTRS mailbox sender rules) or Brevo SMTP.
"""

from __future__ import annotations

import re
import smtplib
import uuid
from typing import Any

from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.html import strip_tags

from aplicativos.integracoes.clients.brevo_smtp import BREVO_SMTP_HOST, BREVO_SMTP_PORT
from aplicativos.integracoes.models import ExternalAPIIntegration
from aplicativos.integracoes.services.external_apis import decrypt_external_api_smtp_secret

from ..models import (
    ClaroPBrokerEmailConfig,
    ClaroPBrokerEmailDispatch,
    ClaroPBrokerOrigin,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .config_service import (
    effective_claro_pbroker_config,
    get_claro_pbroker_integration,
    get_custom_smtp_password,
    is_real_external_allowed,
)
from .normalization import PROJECT_CODE_TO_EMAIL_HEADER
from .state_machine import mark_recoverable_or_intervention, record_pbroker_event
from ..clients.claro_portal import TZ_BRASIL

ALREADY_SENT_STATES = frozenset({
    ClaroPBrokerState.EMAIL_SENT,
    ClaroPBrokerState.AWAITING_OTRS_TICKET,
    ClaroPBrokerState.TICKET_LOCATED,
    ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
    ClaroPBrokerState.REGISTERING,
    ClaroPBrokerState.REGISTERED,
})


def build_solicitation_subject(record: ClaroPBrokerRecord) -> str:
    header_title, _slug = PROJECT_CODE_TO_EMAIL_HEADER.get(
        record.project_code,
        ("PROJETO NÃO IDENTIFICADO", "diversos"),
    )
    clean_project = header_title.replace("PROJETO ", "").strip()
    bl_value = str(record.operator_designation or "").strip()
    return f"[{clean_project}] - SOLICITAÇÃO DE TRATATIVA - REC: {record.rec_id} - BL: {bl_value}"


def resolve_recipients_for_record(record: ClaroPBrokerRecord) -> tuple[list[str], list[str], str]:
    """Return validated (to, cc, error_message). Never falls back to personal emails."""
    cfg = ClaroPBrokerEmailConfig.objects.filter(project_code=record.project_code, active=True).first()
    if not cfg:
        return [], [], f"Nenhuma configuração ativa de destinatários para o projeto {record.canonical_project}."
    to_list = cfg.recipient_list()
    cc_list = cfg.cc_list()
    if not to_list:
        return [], [], f"Destinatários (Para) não configurados para o projeto {record.canonical_project}."
    for addr in (*to_list, *cc_list):
        try:
            validate_email(addr)
        except ValidationError:
            return [], [], f"Endereço de e-mail inválido na configuração do projeto {record.canonical_project}."
    return to_list, cc_list, ""


def _html_to_clean_text(html_body: str) -> str:
    """Strip <head>/<style> blocks before strip_tags so plain-text email is clean for OTRS."""
    without_head = re.sub(r"<head\b[^>]*>.*?</head>", "", html_body, flags=re.IGNORECASE | re.DOTALL)
    without_style = re.sub(r"<style\b[^>]*>.*?</style>", "", without_head, flags=re.IGNORECASE | re.DOTALL)
    raw_text = strip_tags(without_style)
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    return "\n".join(lines)


def render_solicitation_email(record: ClaroPBrokerRecord, *, operation_id: str = "", generated_at=None) -> dict[str, Any]:
    """Render subject, HTML body, and plain text body (identical for preview and send)."""
    header_title, slug = PROJECT_CODE_TO_EMAIL_HEADER.get(
        record.project_code,
        ("PROJETO NÃO IDENTIFICADO", "diversos"),
    )
    portal_dt = record.primary_portal_date
    portal_date_label = (
        timezone.localtime(portal_dt, TZ_BRASIL).strftime("%d/%m/%Y %H:%M:%S")
        if portal_dt
        else "Não informada"
    )
    now_local = timezone.localtime(generated_at or timezone.now(), TZ_BRASIL)
    op_id = operation_id or f"PBK-{record.rec_id}-PREVIEW"
    context = {
        "rec": record,
        "projeto_nome": header_title,
        "projeto_slug": slug,
        "data_portal": portal_date_label,
        "agora": now_local,
        "portal_login_url": "https://nocclaro.com.br/pbroker/#/login",
    }
    html_body = str.__str__(render_to_string("claro_pbroker/emails/tratativa.html", context))
    text_body = _html_to_clean_text(html_body)
    subject = build_solicitation_subject(record)
    return {
        "subject": subject,
        "html_body": html_body,
        "text_body": text_body,
        "operation_id": op_id,
    }


def _send_via_provider(
    *,
    provider_mode: str,
    cfg: dict[str, Any],
    subject: str,
    text_body: str,
    html_body: str,
    to_list: list[str],
    cc_list: list[str],
    connection_override=None,
) -> tuple[str, str, str]:
    """Send message using selected transport. Returns (dispatch_status, sender, error_message)."""
    if provider_mode == ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED:
        sender = cfg.get("email_from") or "claro-pbroker-dev@arion.local"
        conn = connection_override or get_connection(backend="django.core.mail.backends.locmem.EmailBackend")
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=sender,
            to=to_list,
            cc=cc_list or None,
            connection=conn,
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
        return ClaroPBrokerEmailDispatch.Status.SIMULATED, sender, ""

    if provider_mode == ClaroPBrokerEmailDispatch.ProviderMode.BREVO_SMTP:
        brevo = ExternalAPIIntegration.objects.filter(provider=ExternalAPIIntegration.Provider.BREVO).first()
        brevo_cfg = (brevo.config or {}) if brevo else {}
        if not brevo or not brevo.enabled or not brevo.allow_real_sends or not brevo.smtp_secret_ciphertext or not brevo_cfg.get("smtp_login"):
            return (
                ClaroPBrokerEmailDispatch.Status.BLOCKED,
                "",
                "Brevo SMTP não está habilitado ou autorizado para envios reais na Central de Integrações.",
            )
        password = decrypt_external_api_smtp_secret(brevo)
        sender = cfg.get("email_from") or brevo_cfg.get("sender_email") or ""
        if not sender:
            return ClaroPBrokerEmailDispatch.Status.BLOCKED, "", "Remetente de e-mail não configurado."
        conn = connection_override or get_connection(
            backend="django.core.mail.backends.smtp.EmailBackend",
            host=BREVO_SMTP_HOST,
            port=BREVO_SMTP_PORT,
            username=str(brevo_cfg["smtp_login"]).strip(),
            password=password,
            use_tls=True,
            use_ssl=False,
            timeout=15,
        )
    else:
        smtp_host = str(cfg.get("smtp_host") or "").strip()
        smtp_user = str(cfg.get("smtp_username") or "").strip()
        smtp_password = get_custom_smtp_password()
        sender = str(cfg.get("email_from") or smtp_user).strip()
        if not smtp_host or not sender or (smtp_user and not smtp_password):
            return (
                ClaroPBrokerEmailDispatch.Status.BLOCKED,
                sender,
                "Configuração SMTP dedicada incompleta (host, remetente ou credencial ausente no ambiente).",
            )
        conn = connection_override or get_connection(
            backend="django.core.mail.backends.smtp.EmailBackend",
            host=smtp_host,
            port=int(cfg.get("smtp_port") or 587),
            username=smtp_user,
            password=smtp_password,
            use_tls=bool(cfg.get("smtp_use_tls", True)),
            use_ssl=False,
            timeout=15,
        )

    msg = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=sender,
        to=to_list,
        cc=cc_list or None,
        connection=conn,
    )
    msg.encoding = "utf-8"
    msg.attach_alternative(html_body, "text/html")
    try:
        accepted = msg.send(fail_silently=False) == 1
        if accepted:
            return ClaroPBrokerEmailDispatch.Status.SENT, sender, ""
        return ClaroPBrokerEmailDispatch.Status.FAILED, sender, "Servidor SMTP recusou a mensagem."
    except (smtplib.SMTPAuthenticationError, smtplib.SMTPSenderRefused, smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError) as exc:
        code = getattr(exc, "smtp_code", None)
        label = f"SMTP {int(code)}" if code else type(exc).__name__
        return ClaroPBrokerEmailDispatch.Status.FAILED, sender, f"Falha definitiva na transmissão SMTP ({label})."
    except Exception:
        # Connection drop or timeout during DATA may already have queued the email in OTRS!
        return (
            ClaroPBrokerEmailDispatch.Status.UNCERTAIN,
            sender,
            "Resultado indeterminado durante envio SMTP; reconciliar no OTRS antes de qualquer reenvio.",
        )


def dispatch_solicitation_email(
    record: ClaroPBrokerRecord,
    *,
    integration=None,
    origin: str = ClaroPBrokerOrigin.MANUAL,
    actor=None,
    request=None,
    run=None,
    allow_reconciled_resend: bool = False,
    connection_override=None,
) -> dict[str, Any]:
    """Idempotently dispatch one Claro PBroker solicitation email.

    Enforces:
    - Duplicate prevention via row lock + state check + email_operation_key.
    - No automatic resend if a prior dispatch had UNCERTAIN status.
    - Forced simulation mode whenever DEV/simulation or real external lock is active.
    """
    target_integration = integration or get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(target_integration)
    real_allowed = is_real_external_allowed(target_integration)
    effective_provider = (
        cfg["email_provider"]
        if real_allowed and cfg["email_provider"] != ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED
        else ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED
    )

    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
        if locked.is_historical_import:
            return {"ok": False, "status": "blocked_historical", "message": "Registros históricos importados não disparam e-mail."}
        if locked.is_simulated and (not cfg["simulation_mode"] or effective_provider != ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED):
            return {
                "ok": False,
                "status": "blocked_simulated_real",
                "message": "Registro simulado/homologação isolado: envio externo real é permanentemente bloqueado para este registro.",
            }
        if locked.state == ClaroPBrokerState.DISCARDED:
            return {"ok": False, "status": "blocked_discarded", "message": "REC cancelada/descartada não pode enviar e-mail."}
        if locked.has_external_ticket or locked.state in ALREADY_SENT_STATES or locked.email_operation_key:
            return {"ok": False, "status": "duplicate_prevented", "message": "Envio duplicado bloqueado: REC já enviada ou registrada."}

        has_uncertain = locked.email_dispatches.filter(status=ClaroPBrokerEmailDispatch.Status.UNCERTAIN).exists()
        if has_uncertain and not allow_reconciled_resend:
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.EMAIL,
                error_message="Envio anterior teve resultado indeterminado; confirme no OTRS antes de reenviar.",
                error_code="email_uncertain_block",
                force_intervention=True,
                actor=actor,
                run=run,
            )
            return {
                "ok": False,
                "status": "uncertain_blocked",
                "message": "Reenvio automático bloqueado devido a tentativa anterior com resultado indeterminado.",
            }

        to_list, cc_list, recipient_error = resolve_recipients_for_record(locked)
        if recipient_error:
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.EMAIL,
                error_message=recipient_error,
                error_code="missing_recipients",
                force_intervention=True,
                actor=actor,
                run=run,
            )
            return {"ok": False, "status": "missing_recipients", "message": recipient_error}

        operation_id = f"PBK-{locked.rec_id}-{uuid.uuid4().hex[:12].upper()}"
        rendered = render_solicitation_email(locked, operation_id=operation_id)
        previous_state = locked.state

    # Execute network/SMTP call outside any open DB transaction!
    dispatch_status, sender_effective, error_message = _send_via_provider(
        provider_mode=effective_provider,
        cfg=cfg,
        subject=rendered["subject"],
        text_body=rendered["text_body"],
        html_body=rendered["html_body"],
        to_list=to_list,
        cc_list=cc_list,
        connection_override=connection_override,
    )

    now = timezone.now()
    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
        dispatch = ClaroPBrokerEmailDispatch.objects.create(
            record=locked,
            operation_id=operation_id,
            subject=rendered["subject"][:300],
            sender_effective=sender_effective[:254],
            recipients_effective=to_list,
            cc_effective=cc_list,
            provider_mode=effective_provider,
            status=dispatch_status,
            error_message=error_message[:240],
            origin=origin,
            triggered_by=actor if getattr(actor, "is_authenticated", False) else None,
            created_at=now,
        )

        if dispatch_status in {ClaroPBrokerEmailDispatch.Status.SENT, ClaroPBrokerEmailDispatch.Status.SIMULATED}:
            locked.state = ClaroPBrokerState.AWAITING_OTRS_TICKET
            locked.email_sent_at = now
            locked.origin_send = origin
            locked.sent_by_label = (
                (actor.get_full_name() or actor.get_username())
                if actor and getattr(actor, "is_authenticated", False)
                else "worker"
            )[:150]
            locked.email_operation_key = operation_id
            locked.failed_stage = ClaroPBrokerRecord.FailedStage.NONE
            locked.last_error = ""
            locked.last_error_code = ""
            locked.next_attempt_at = None
            locked.save(update_fields=(
                "state",
                "email_sent_at",
                "origin_send",
                "sent_by_label",
                "email_operation_key",
                "failed_stage",
                "last_error",
                "last_error_code",
                "next_attempt_at",
                "updated_at",
            ))
            record_pbroker_event(
                record=locked,
                action="EMAIL_SENT" if dispatch_status == ClaroPBrokerEmailDispatch.Status.SENT else "EMAIL_SIMULATED",
                previous_state=previous_state,
                new_state=locked.state,
                actor=actor,
                justification=f"Solicitação enviada ({dispatch.get_provider_mode_display()}) · op={operation_id}.",
                metadata={
                    "operation_id": operation_id,
                    "provider_mode": effective_provider,
                    "recipient_count": len(to_list),
                    "cc_count": len(cc_list),
                    "simulated": dispatch_status == ClaroPBrokerEmailDispatch.Status.SIMULATED,
                },
                run=run,
                request=request,
                audit_description=f"E-mail de tratativa da REC {locked.rec_id} ({dispatch.get_status_display()})",
            )
            return {"ok": True, "status": dispatch_status.lower(), "dispatch": dispatch, "record": locked}

        force_human = dispatch_status in {
            ClaroPBrokerEmailDispatch.Status.UNCERTAIN,
            ClaroPBrokerEmailDispatch.Status.BLOCKED,
        }
        mark_recoverable_or_intervention(
            record=locked,
            stage=ClaroPBrokerRecord.FailedStage.EMAIL,
            error_message=error_message or "Falha ao enviar e-mail de tratativa.",
            error_code=f"email_{dispatch_status.lower()}",
            max_retries=cfg["max_retries"],
            force_intervention=force_human,
            actor=actor,
            run=run,
            metadata={"operation_id": operation_id, "provider_mode": effective_provider},
        )
        return {"ok": False, "status": dispatch_status.lower(), "dispatch": dispatch, "message": error_message}
