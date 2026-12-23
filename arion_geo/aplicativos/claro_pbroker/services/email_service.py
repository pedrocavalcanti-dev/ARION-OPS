"""Solicitation email rendering, preview, and idempotent dispatch for Claro PBroker.

Important operational notes:
- No personal fallback email is ever hardcoded.
- DEV and simulation mode always use a safe simulated backend with zero real recipients.
- Indeterminate send failures never auto-resend; they require human reconciliation.
- Supports dedicated SMTP (preserving legacy OTRS mailbox sender rules) or Brevo SMTP.
"""

from __future__ import annotations

from datetime import timezone as dt_timezone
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
    AUTOMATED_RESPONSIBLE_LABEL,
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
from .eligibility import evaluate_record_eligibility
from .normalization import PROJECT_CODE_TO_EMAIL_HEADER
from .state_machine import mark_recoverable_or_intervention, record_pbroker_event
from ..clients.claro_portal import TZ_BRASIL

CLARO_PBROKER_SENDER_NAME = "ARION OPS - Claro PBroker"

EMAIL_PROJECT_THEMES: dict[str, dict[str, str]] = {
    "bb": {
        "banner_bg": "#f8f6ec",
        "banner_border": "#ede7c8",
        "eyebrow_color": "#0038a8",
        "dot_color": "#0038a8",
        "accent_bar": "#f7c70f",
        "fallback_text": "BB",
    },
    "caixa": {
        "banner_bg": "#eef4fb",
        "banner_border": "#d6e4f5",
        "eyebrow_color": "#005ca9",
        "dot_color": "#005ca9",
        "accent_bar": "#005ca9",
        "fallback_text": "CEF",
    },
    "correios": {
        "banner_bg": "#fbf8e8",
        "banner_border": "#efe6be",
        "eyebrow_color": "#7a5b00",
        "dot_color": "#7a5b00",
        "accent_bar": "#ffcc00",
        "fallback_text": "ECT",
    },
    "carrefour": {
        "banner_bg": "#eef2fa",
        "banner_border": "#d6dff2",
        "eyebrow_color": "#003087",
        "dot_color": "#003087",
        "accent_bar": "#003087",
        "fallback_text": "CRF",
    },
    "diversos": {
        "banner_bg": "#f4f5f8",
        "banner_border": "#e4e7ee",
        "eyebrow_color": "#4b5563",
        "dot_color": "#4b5563",
        "accent_bar": "#6b7280",
        "fallback_text": "AR",
    },
}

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
    theme = EMAIL_PROJECT_THEMES.get(slug, EMAIL_PROJECT_THEMES["diversos"])
    context = {
        "rec": record,
        "projeto_nome": header_title,
        "projeto_slug": slug,
        "projeto_theme": theme,
        "data_portal": portal_date_label,
        "agora": now_local,
        "operation_id": op_id,
        "portal_login_url": "https://nocclaro.com.br/pbroker/#/login",
    }
    html_body = str.__str__(render_to_string("claro_pbroker/emails/tratativa.html", context))
    text_body = _html_to_clean_text(html_body)
    if op_id and not op_id.endswith("-PREVIEW") and not op_id.endswith("-HOMOLOG"):
        text_body = f"{text_body}\nOperação ARION OPS: {op_id}"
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
    operation_id: str = "",
    rec_id: str = "",
    connection_override=None,
) -> tuple[str, str, str]:
    """Send message using selected transport. Returns (dispatch_status, sender, error_message)."""
    extra_headers: dict[str, str] = {}
    if operation_id:
        extra_headers["X-Arion-PBroker-Op"] = str(operation_id)[:80]
    if rec_id:
        extra_headers["X-Arion-PBroker-Rec"] = str(rec_id)[:40]

    if provider_mode == ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED:
        sender = cfg.get("email_from") or "claro-pbroker-dev@arion.local"
        conn = connection_override or get_connection(backend="django.core.mail.backends.locmem.EmailBackend")
        msg = EmailMultiAlternatives(
            subject=subject,
            body=text_body,
            from_email=sender,
            to=to_list,
            cc=cc_list or None,
            headers=extra_headers or None,
            connection=conn,
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send(fail_silently=False)
        return ClaroPBrokerEmailDispatch.Status.SIMULATED, sender, ""

    if provider_mode == ClaroPBrokerEmailDispatch.ProviderMode.BREVO_SMTP:
        brevo = ExternalAPIIntegration.objects.filter(provider=ExternalAPIIntegration.Provider.BREVO).first()
        brevo_cfg = (brevo.config or {}) if brevo else {}
        if not brevo or not brevo.smtp_secret_ciphertext or not brevo_cfg.get("smtp_login"):
            return (
                ClaroPBrokerEmailDispatch.Status.BLOCKED,
                "",
                "Brevo SMTP não possui login e chave SMTP protegidos na Central de Integrações.",
            )
        password = decrypt_external_api_smtp_secret(brevo)
        sender_addr = str(cfg.get("email_from") or brevo_cfg.get("sender_email") or "").strip()
        if not sender_addr:
            return ClaroPBrokerEmailDispatch.Status.BLOCKED, "", "Remetente de e-mail não configurado."
        if "<" in sender_addr and ">" in sender_addr:
            sender_addr = sender_addr.split("<", 1)[1].split(">", 1)[0].strip()
        from_header = f"{CLARO_PBROKER_SENDER_NAME} <{sender_addr}>"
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
        sender = from_header
    else:
        smtp_host = str(cfg.get("smtp_host") or "").strip()
        smtp_user = str(cfg.get("smtp_username") or "").strip()
        smtp_password = get_custom_smtp_password()
        sender_addr = str(cfg.get("email_from") or smtp_user).strip()
        if not smtp_host or not sender_addr or (smtp_user and not smtp_password):
            return (
                ClaroPBrokerEmailDispatch.Status.BLOCKED,
                sender_addr,
                "Configuração SMTP dedicada incompleta (host, remetente ou credencial ausente no ambiente).",
            )
        if "<" in sender_addr and ">" in sender_addr:
            sender = sender_addr
        else:
            sender = f"{CLARO_PBROKER_SENDER_NAME} <{sender_addr}>"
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
        headers=extra_headers or None,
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


def _pre_send_reconcile(
    record: ClaroPBrokerRecord,
    *,
    integration,
    cfg: dict[str, Any],
    portal_client=None,
    otrs_client=None,
    actor=None,
    request=None,
    run=None,
) -> dict[str, Any] | None:
    """Before any real operational email, check Claro origin and OTRS via ServiceUp API."""
    from datetime import timedelta
    from aplicativos.integracoes.clients.factory import configured_otrs_client, otrs_configuration_notice
    from aplicativos.integracoes.models import Integration as CoreIntegration
    from .config_service import build_claro_portal_client, is_real_collection_allowed
    from .otrs_locator import evaluate_otrs_candidates

    # 1. Re-check Portal Claro origin for an externally registered ticket
    if portal_client is not None or is_real_collection_allowed(integration):
        own_client = portal_client is None
        try:
            client = build_claro_portal_client(integration, client_override=portal_client)
            if own_client:
                client.__enter__()
            try:
                detail = client.get_rec_detail(record.recovery_number or record.rec_id)
            finally:
                if own_client:
                    client.close()
            ext_ticket = str((detail or {}).get("chamado_operadora", "") or "").strip()
            if ext_ticket:
                now = timezone.now()
                with transaction.atomic():
                    locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                    prev = locked.state
                    meta = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
                    meta["registration_confirmation"] = {
                        "source": "origin_preexisting",
                        "origin_external_ticket": ext_ticket,
                        "ticket_otrs": str(locked.otrs_ticket_number or "").strip(),
                        "confirmed_at_utc": now.isoformat(),
                        "submitted_by_arion": False,
                    }
                    locked.operator_ticket_external = ext_ticket[:80]
                    locked.state = ClaroPBrokerState.REGISTERED
                    locked.registered_at = locked.registered_at or now
                    locked.email_operation_key = None
                    locked.last_error = ""
                    locked.last_error_code = ""
                    locked.claro_payload_meta = meta
                    locked.save(update_fields=(
                        "operator_ticket_external", "state", "registered_at",
                        "email_operation_key", "last_error", "last_error_code",
                        "claro_payload_meta", "updated_at",
                    ))
                    record_pbroker_event(
                        record=locked,
                        action="EXTERNAL_TICKET_DETECTED",
                        previous_state=prev,
                        new_state=locked.state,
                        actor=actor,
                        request=request,
                        run=run,
                        justification=f"Envio bloqueado: chamado {ext_ticket} já constava previamente registrado na origem (Portal Claro).",
                        metadata={"operator_ticket_external": ext_ticket, "stage": "pre_send", "registration_source": "origin_preexisting"},
                    )
                return {
                    "ok": False,
                    "status": "already_registered_origin",
                    "message": f"Envio bloqueado: REC já possui chamado {ext_ticket} registrado no Portal Claro.",
                }
        except Exception as exc:
            # FAIL-CLOSED: failure to verify origin on Portal Claro MUST abort real email dispatch!
            err_msg = (
                "Envio abortado (fail-closed): não foi possível consultar o Portal Claro antes do disparo "
                f"({type(exc).__name__})."
            )
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                locked.email_operation_key = None
                locked.save(update_fields=("email_operation_key", "updated_at"))
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.EMAIL,
                    error_message=err_msg,
                    error_code="pre_send_origin_unavailable",
                    max_retries=cfg["max_retries"],
                    actor=actor,
                    run=run,
                    metadata={"stage": "pre_send_claro", "error_type": type(exc).__name__},
                )
            return {
                "ok": False,
                "status": "pre_send_origin_unavailable",
                "message": err_msg,
            }

    # 2. Re-check OTRS via ServiceUp API for an existing ticket matching this REC (FAIL-CLOSED)
    from .otrs_locator import classify_otrs_candidates, compute_pre_send_window

    now = timezone.now().astimezone(dt_timezone.utc)
    since, until = compute_pre_send_window(record, now=now)
    raw_rows = []
    otrs_check_error = ""
    if otrs_client is not None:
        try:
            raw_rows = otrs_client.find_pbroker_tickets(rec_id=record.rec_id, since=since, until=until, limit=25)
        except Exception as exc:
            otrs_check_error = f"Falha ao consultar OTRS via ServiceUp API antes do disparo ({type(exc).__name__})."
    else:
        otrs_integ = CoreIntegration.objects.filter(key=CoreIntegration.Key.OTRS).first()
        notice = otrs_configuration_notice(otrs_integ) if otrs_integ else "Integração ServiceUp / OTRS não configurada."
        if notice:
            otrs_check_error = f"ServiceUp / OTRS indisponível para pré-verificação: {notice}"
        else:
            try:
                raw_rows = configured_otrs_client(otrs_integ).find_pbroker_tickets(
                    rec_id=record.rec_id, since=since, until=until, limit=25,
                )
            except Exception as exc:
                otrs_check_error = f"Falha ao consultar OTRS via ServiceUp API antes do disparo ({type(exc).__name__})."

    if otrs_check_error:
        with transaction.atomic():
            locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
            locked.email_operation_key = None
            locked.save(update_fields=("email_operation_key", "updated_at"))
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.EMAIL,
                error_message=f"Envio abortado (fail-closed): {otrs_check_error}",
                error_code="pre_send_otrs_unavailable",
                max_retries=cfg["max_retries"],
                actor=actor,
                run=run,
                metadata={"stage": "pre_send_otrs"},
            )
        return {
            "ok": False,
            "status": "pre_send_otrs_unavailable",
            "message": f"Envio abortado (fail-closed): {otrs_check_error}",
        }
    if raw_rows:
        decision, chosen, candidates, diagnostic_reason = classify_otrs_candidates(
            raw_rows,
            rec_id=record.rec_id,
            bl_dados=record.operator_designation,
            sender_hint=cfg.get("email_sender_hint", "arion"),
            since=since,
            until=until,
        )
        if decision == "unequivocal" and chosen is not None:
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                prev = locked.state
                meta = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
                meta["otrs_correlation"] = {
                    "status": "unequivocal",
                    "mode": "pre_send",
                    "verified_at_utc": now.isoformat(),
                    "window_since_utc": since.isoformat(),
                    "window_until_utc": until.isoformat(),
                    "ticket_opened_at_utc": chosen.created_at,
                    "ticket_opened_at_sp": chosen.created_at_sp,
                    "bl_match": chosen.bl_match,
                }
                locked.otrs_ticket_number = chosen.ticket_number
                locked.otrs_ticket_external_id = chosen.ticket_id
                locked.otrs_queue_name = chosen.queue_name[:200]
                locked.otrs_ticket_opened_at = chosen.opened_at_utc
                locked.otrs_candidates = [chosen.to_safe_dict()]
                locked.otrs_located_at = now
                locked.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
                locked.email_operation_key = None
                locked.last_error = ""
                locked.last_error_code = ""
                locked.claro_payload_meta = meta
                locked.save(update_fields=(
                    "otrs_ticket_number", "otrs_ticket_external_id", "otrs_queue_name",
                    "otrs_ticket_opened_at", "otrs_candidates", "otrs_located_at", "state",
                    "email_operation_key", "last_error", "last_error_code", "claro_payload_meta", "updated_at",
                ))
                record_pbroker_event(
                    record=locked,
                    action="OTRS_TICKET_PRE_SEND_RECONCILED",
                    previous_state=prev,
                    new_state=locked.state,
                    actor=actor,
                    request=request,
                    run=run,
                    justification=f"Envio bloqueado: Ticket OTRS {chosen.ticket_number} já existia na janela da REC e foi vinculado de forma inequívoca via ServiceUp API.",
                    metadata={
                        "ticket_number": chosen.ticket_number,
                        "ticket_id": chosen.ticket_id,
                        "queue_name": chosen.queue_name,
                        "ticket_opened_at_utc": chosen.created_at,
                    },
                )
            return {
                "ok": False,
                "status": "already_exists_otrs",
                "message": f"Envio bloqueado: Ticket OTRS {chosen.ticket_number} já existe para esta REC e foi vinculado automaticamente.",
            }
        if decision in {"ambiguous", "divergent_or_unconfirmed"}:
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                meta = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
                meta["otrs_correlation"] = {
                    "status": decision,
                    "mode": "pre_send",
                    "checked_at_utc": now.isoformat(),
                    "window_since_utc": since.isoformat(),
                    "window_until_utc": until.isoformat(),
                    "candidate_count": len(candidates),
                }
                locked.otrs_candidates = [c.to_safe_dict() for c in candidates[:10]]
                locked.email_operation_key = None
                locked.claro_payload_meta = meta
                locked.save(update_fields=("otrs_candidates", "email_operation_key", "claro_payload_meta", "updated_at"))
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.OTRS,
                    error_message=f"Envio bloqueado antes do disparo: {diagnostic_reason}",
                    error_code="otrs_multiple_candidates_pre_send" if decision == "ambiguous" else "otrs_unconfirmed_pre_send",
                    force_intervention=True,
                    actor=actor,
                    run=run,
                    metadata={"decision": decision, "candidate_numbers": [c.ticket_number for c in candidates[:10]]},
                )
            return {
                "ok": False,
                "status": "otrs_ambiguous_pre_send" if decision == "ambiguous" else "otrs_unconfirmed_pre_send",
                "message": f"Envio bloqueado: {diagnostic_reason}",
            }
    return None


def dispatch_solicitation_email(
    record: ClaroPBrokerRecord,
    *,
    integration=None,
    origin: str = ClaroPBrokerOrigin.MANUAL,
    actor=None,
    request=None,
    run=None,
    allow_reconciled_resend: bool = False,
    exceptional_designation_override: bool = False,
    justification: str = "",
    connection_override=None,
    portal_client=None,
    otrs_client=None,
) -> dict[str, Any]:
    """Idempotently dispatch one Claro PBroker solicitation email.

    Enforces:
    - Duplicate prevention via row lock + atomic reservation of email_operation_key.
    - Pre-send origin (Claro) and OTRS (ServiceUp API) reconciliation before real sends.
    - No automatic resend if a prior dispatch had UNCERTAIN status.
    - Exceptional manual-only override for non-standard designations with mandatory
      justification, authorization, and duplicate verification (never allowed automatically).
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
    justification_clean = str(justification or "").strip()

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

        from .closed_monitor import is_rec_confirmed_closed_in_mirror, reconcile_active_pbroker_records_with_closed

        closed_mirror = is_rec_confirmed_closed_in_mirror(locked.rec_id)
        if closed_mirror is not None:
            reconcile_active_pbroker_records_with_closed(rec_ids=[locked.rec_id])
            return {
                "ok": False,
                "status": "blocked_origin_closed",
                "message": f"Envio bloqueado: REC {locked.rec_id} já consta confirmadamente encerrada (status F) no Portal Claro.",
            }

        eligibility = evaluate_record_eligibility(locked, check_cmdb=False)
        is_ineligible = locked.state == ClaroPBrokerState.BLOCKED_DESIGNATION or not eligibility.eligible
        allow_exceptional = bool(
            exceptional_designation_override
            and origin == ClaroPBrokerOrigin.MANUAL
            and actor is not None
            and getattr(actor, "is_authenticated", False)
            and len(justification_clean) >= 5
        )
        if is_ineligible and not allow_exceptional:
            previous_blocked = locked.state
            meta = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
            meta["eligibility"] = eligibility.to_meta_dict()
            locked.state = ClaroPBrokerState.BLOCKED_DESIGNATION
            locked.last_error = eligibility.reason[:240]
            locked.last_error_code = "designation_ineligible"
            locked.next_attempt_at = None
            locked.claro_payload_meta = meta
            locked.save(update_fields=(
                "state", "last_error", "last_error_code", "next_attempt_at", "claro_payload_meta", "updated_at",
            ))
            record_pbroker_event(
                record=locked,
                action="SEND_BLOCKED_DESIGNATION",
                previous_state=previous_blocked,
                new_state=locked.state,
                actor=actor,
                request=request,
                run=run,
                justification=eligibility.reason,
                metadata={
                    "origin": origin,
                    "normalized_designation": eligibility.normalized_designation,
                    "reason_code": eligibility.reason_code,
                },
                audit_result="FAILED",
                audit_description=f"Envio bloqueado para REC {locked.rec_id}: designação fora do padrão",
            )
            return {
                "ok": False,
                "status": "blocked_ineligible_designation",
                "message": eligibility.reason,
            }

        if locked.has_external_ticket or locked.has_otrs_ticket or locked.state in ALREADY_SENT_STATES or locked.email_operation_key:
            return {"ok": False, "status": "duplicate_prevented", "message": "Envio duplicado bloqueado: REC já enviada, correlacionada ou registrada."}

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
        # Reserve the unique operation key BEFORE releasing the row lock to prevent concurrent double-sends.
        locked.email_operation_key = operation_id
        locked.save(update_fields=("email_operation_key", "updated_at"))
        rendered = render_solicitation_email(locked, operation_id=operation_id)
        previous_state = locked.state

    # Before any real external email, reconcile Claro origin and OTRS via ServiceUp API!
    if effective_provider != ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED and not allow_reconciled_resend:
        reconciled = _pre_send_reconcile(
            record,
            integration=target_integration,
            cfg=cfg,
            portal_client=portal_client,
            otrs_client=otrs_client,
            actor=actor,
            request=request,
            run=run,
        )
        if reconciled is not None:
            return reconciled

    # Execute network/SMTP call outside any open DB transaction!
    dispatch_status, sender_effective, error_message = _send_via_provider(
        provider_mode=effective_provider,
        cfg=cfg,
        subject=rendered["subject"],
        text_body=rendered["text_body"],
        html_body=rendered["html_body"],
        to_list=to_list,
        cc_list=cc_list,
        operation_id=operation_id,
        rec_id=record.rec_id,
        connection_override=connection_override,
    )

    now = timezone.now().astimezone(dt_timezone.utc)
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
                else AUTOMATED_RESPONSIBLE_LABEL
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
            action_name = (
                "EXCEPTIONAL_MANUAL_SEND"
                if (is_ineligible and allow_exceptional)
                else ("EMAIL_SENT" if dispatch_status == ClaroPBrokerEmailDispatch.Status.SENT else "EMAIL_SIMULATED")
            )
            just_text = (
                f"Envio manual excepcional autorizado ({dispatch.get_provider_mode_display()}) · op={operation_id}. Justificativa: {justification_clean}"
                if (is_ineligible and allow_exceptional)
                else f"Solicitação enviada ({dispatch.get_provider_mode_display()}) · op={operation_id}."
            )
            record_pbroker_event(
                record=locked,
                action=action_name,
                previous_state=previous_state,
                new_state=locked.state,
                actor=actor,
                justification=just_text,
                metadata={
                    "operation_id": operation_id,
                    "provider_mode": effective_provider,
                    "recipient_count": len(to_list),
                    "cc_count": len(cc_list),
                    "simulated": dispatch_status == ClaroPBrokerEmailDispatch.Status.SIMULATED,
                    "exceptional_designation_override": bool(is_ineligible and allow_exceptional),
                },
                run=run,
                request=request,
                audit_description=f"E-mail de tratativa da REC {locked.rec_id} ({dispatch.get_status_display()})",
            )
            return {"ok": True, "status": dispatch_status.lower(), "dispatch": dispatch, "record": locked}

        # Definitive FAILED or BLOCKED releases reservation for controlled retry; UNCERTAIN keeps lock!
        if dispatch_status in {ClaroPBrokerEmailDispatch.Status.FAILED, ClaroPBrokerEmailDispatch.Status.BLOCKED}:
            locked.email_operation_key = None
            locked.save(update_fields=("email_operation_key", "updated_at"))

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


def resend_solicitation_email(
    record: ClaroPBrokerRecord,
    *,
    justification: str,
    actor,
    integration=None,
    request=None,
    run=None,
    exceptional_designation_override: bool = False,
    connection_override=None,
    portal_client=None,
    otrs_client=None,
) -> dict[str, Any]:
    """Controlled, audited manual resend of a Claro PBroker solicitation email.

    Always re-checks Claro origin, OTRS (via ServiceUp API), and dispatch history
    BEFORE transmitting a new message. Never resends if a ticket already exists
    in OTRS or Claro, or if the record failed only during Claro registration.
    """
    justification_clean = str(justification or "").strip()
    if len(justification_clean) < 5:
        return {"ok": False, "status": "missing_justification", "message": "Informe uma justificativa válida (mínimo de 5 caracteres) para o reenvio."}
    if actor is None or not getattr(actor, "is_authenticated", False):
        return {"ok": False, "status": "actor_required", "message": "Reenvio de e-mail exige execução humana autenticada."}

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
            return {"ok": False, "status": "blocked_historical", "message": "Registros históricos importados não permitem reenvio de e-mail."}
        if locked.is_simulated and (not cfg["simulation_mode"] or effective_provider != ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED):
            return {
                "ok": False,
                "status": "blocked_simulated_real",
                "message": "Registro simulado isolado: reenvio externo real é permanentemente bloqueado.",
            }
        if locked.state in {ClaroPBrokerState.REGISTERED, ClaroPBrokerState.DISCARDED}:
            return {"ok": False, "status": "blocked_terminal", "message": "REC já registrada ou cancelada não permite reenvio de e-mail."}
        if locked.has_external_ticket:
            return {
                "ok": False,
                "status": "already_registered_origin",
                "message": f"Reenvio bloqueado: REC já possui chamado {locked.operator_ticket_external} registrado na Claro.",
            }
        if locked.has_otrs_ticket or locked.failed_stage == ClaroPBrokerRecord.FailedStage.REGISTER:
            return {
                "ok": False,
                "status": "blocked_register_stage",
                "message": (
                    "Reenvio de e-mail bloqueado: já existe Ticket OTRS localizado ou falha restrita à etapa "
                    "de registro na Claro. Utilize 'Reprocessar registro no Portal Claro'."
                ),
            }

        eligibility = evaluate_record_eligibility(locked, check_cmdb=False)
        is_ineligible = locked.state == ClaroPBrokerState.BLOCKED_DESIGNATION or not eligibility.eligible
        if is_ineligible and not exceptional_designation_override:
            return {
                "ok": False,
                "status": "blocked_ineligible_designation",
                "message": f"Reenvio bloqueado: {eligibility.reason} Marque o tratamento manual excepcional se autorizado.",
            }

        to_list, cc_list, recipient_error = resolve_recipients_for_record(locked)
        if recipient_error:
            return {"ok": False, "status": "missing_recipients", "message": recipient_error}

        prior_dispatches_count = locked.email_dispatches.count()
        previous_op_key = locked.email_operation_key
        previous_state = locked.state
        seq = prior_dispatches_count + 1
        operation_id = f"PBK-{locked.rec_id}-R{seq}-{uuid.uuid4().hex[:8].upper()}"
        locked.email_operation_key = operation_id
        locked.save(update_fields=("email_operation_key", "updated_at"))
        rendered = render_solicitation_email(locked, operation_id=operation_id)

    # Mandatory pre-resend check against Portal Claro and OTRS (even if previous send existed!).
    should_reconcile = (
        effective_provider != ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED
        or portal_client is not None
        or otrs_client is not None
    )
    if should_reconcile:
        reconciled = _pre_send_reconcile(
            record,
            integration=target_integration,
            cfg=cfg,
            portal_client=portal_client,
            otrs_client=otrs_client,
            actor=actor,
            request=request,
            run=run,
        )
        if reconciled is not None:
            # Restore prior operation key if _pre_send_reconcile cleared it on failure/availability error
            if reconciled.get("status") in {"pre_send_origin_unavailable", "pre_send_otrs_unavailable"} and previous_op_key:
                with transaction.atomic():
                    locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                    if not locked.email_operation_key:
                        locked.email_operation_key = previous_op_key
                        locked.save(update_fields=("email_operation_key", "updated_at"))
            return reconciled

    dispatch_status, sender_effective, error_message = _send_via_provider(
        provider_mode=effective_provider,
        cfg=cfg,
        subject=rendered["subject"],
        text_body=rendered["text_body"],
        html_body=rendered["html_body"],
        to_list=to_list,
        cc_list=cc_list,
        operation_id=operation_id,
        rec_id=record.rec_id,
        connection_override=connection_override,
    )

    now = timezone.now().astimezone(dt_timezone.utc)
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
            origin=ClaroPBrokerOrigin.MANUAL,
            triggered_by=actor,
            created_at=now,
        )

        if dispatch_status in {ClaroPBrokerEmailDispatch.Status.SENT, ClaroPBrokerEmailDispatch.Status.SIMULATED}:
            locked.state = ClaroPBrokerState.AWAITING_OTRS_TICKET
            locked.email_sent_at = now
            locked.origin_send = ClaroPBrokerOrigin.MANUAL
            locked.sent_by_label = (actor.get_full_name() or actor.get_username())[:150]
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
                action="EMAIL_RESENT",
                previous_state=previous_state,
                new_state=locked.state,
                actor=actor,
                justification=(
                    f"Reenvio manual autorizado ({dispatch.get_provider_mode_display()}) · op={operation_id} "
                    f"(após pré-verificação Claro/OTRS sem duplicidade). Justificativa: {justification_clean}"
                ),
                metadata={
                    "operation_id": operation_id,
                    "previous_operation_id": previous_op_key or "",
                    "prior_dispatches_count": prior_dispatches_count,
                    "provider_mode": effective_provider,
                    "recipient_count": len(to_list),
                    "cc_count": len(cc_list),
                    "simulated": dispatch_status == ClaroPBrokerEmailDispatch.Status.SIMULATED,
                    "exceptional_designation_override": bool(is_ineligible and exceptional_designation_override),
                },
                run=run,
                request=request,
                audit_description=f"Reenvio manual de e-mail da REC {locked.rec_id} ({dispatch.get_status_display()})",
            )
            return {"ok": True, "status": dispatch_status.lower(), "dispatch": dispatch, "record": locked}

        if dispatch_status in {ClaroPBrokerEmailDispatch.Status.FAILED, ClaroPBrokerEmailDispatch.Status.BLOCKED}:
            locked.email_operation_key = previous_op_key
            locked.save(update_fields=("email_operation_key", "updated_at"))

        force_human = dispatch_status in {
            ClaroPBrokerEmailDispatch.Status.UNCERTAIN,
            ClaroPBrokerEmailDispatch.Status.BLOCKED,
        }
        mark_recoverable_or_intervention(
            record=locked,
            stage=ClaroPBrokerRecord.FailedStage.EMAIL,
            error_message=error_message or "Falha ao reenviar e-mail de tratativa.",
            error_code=f"email_resend_{dispatch_status.lower()}",
            max_retries=cfg["max_retries"],
            force_intervention=force_human,
            actor=actor,
            run=run,
            metadata={"operation_id": operation_id, "provider_mode": effective_provider, "resend": True},
        )
        return {"ok": False, "status": dispatch_status.lower(), "dispatch": dispatch, "message": error_message}


def send_homologation_email(
    record: ClaroPBrokerRecord,
    *,
    test_recipient: str,
    actor=None,
    request=None,
    connection_override=None,
) -> dict[str, Any]:
    """Send one isolated homologation email using the official HTML template via Brevo SMTP.

    Never sends to operational OTRS/project mailboxes, never alters REC operational state,
    never creates a dispatch lock, and never triggers OTRS lookup or Portal Claro writes.
    """
    target_email = str(test_recipient or "").strip()
    try:
        validate_email(target_email)
    except ValidationError:
        return {"ok": False, "message": "Informe um endereço de e-mail válido para a caixa controlada de homologação."}

    blocked_targets: set[str] = set()
    for cfg_row in ClaroPBrokerEmailConfig.objects.all():
        for addr in (*cfg_row.recipient_list(), *cfg_row.cc_list()):
            blocked_targets.add(addr.strip().casefold())
    brevo = ExternalAPIIntegration.objects.filter(provider=ExternalAPIIntegration.Provider.BREVO).first()
    brevo_cfg = (brevo.config or {}) if brevo else {}
    for key in ("quality_recipient", "quality_cc"):
        val = str(brevo_cfg.get(key) or "").strip().casefold()
        if val:
            blocked_targets.add(val)

    if target_email.casefold() in blocked_targets:
        return {
            "ok": False,
            "message": (
                "Envio de homologação bloqueado: o endereço informado coincide com uma caixa operacional "
                "(OTRS / projeto / Qualidade). Informe uma caixa controlada de testes."
            ),
        }

    if not brevo or not brevo.smtp_secret_ciphertext or not brevo_cfg.get("smtp_login"):
        return {
            "ok": False,
            "message": "Brevo SMTP não está configurado com login e chave protegida na Central de Integrações.",
        }

    pbroker_cfg = effective_claro_pbroker_config()
    sender_email = str(pbroker_cfg.get("email_from") or brevo_cfg.get("sender_email") or "").strip()
    if not sender_email or sender_email.endswith(".invalid"):
        sender_email = str(brevo_cfg.get("sender_email") or "").strip()
    if not sender_email:
        return {"ok": False, "message": "Remetente de e-mail não configurado na integração Brevo."}

    rendered = render_solicitation_email(record, operation_id=f"PBK-{record.rec_id}-HOMOLOG")
    homolog_subject = f"[HOMOLOGAÇÃO ARION OPS] {rendered['subject']}"
    homolog_text = (
        "HOMOLOGAÇÃO CONTROLADA CLARO PBROKER — ARION OPS\n"
        "Esta mensagem destina-se apenas à validação visual e de transporte SMTP.\n"
        "Não altera o estado da REC e não deve ser encaminhada para caixas operacionais do OTRS.\n\n"
        + rendered["text_body"]
    )
    status, sender_effective, error_message = _send_via_provider(
        provider_mode=ClaroPBrokerEmailDispatch.ProviderMode.BREVO_SMTP,
        cfg={**pbroker_cfg, "email_from": sender_email},
        subject=homolog_subject,
        text_body=homolog_text,
        html_body=rendered["html_body"],
        to_list=[target_email],
        cc_list=[],
        connection_override=connection_override,
    )
    ok = status == ClaroPBrokerEmailDispatch.Status.SENT
    record_pbroker_event(
        record=record,
        action="HOMOLOGATION_EMAIL_SENT" if ok else "HOMOLOGATION_EMAIL_FAILED",
        previous_state=record.state,
        new_state=record.state,
        actor=actor,
        request=request,
        justification=(
            f"E-mail de HOMOLOGAÇÃO enviado via Brevo SMTP para caixa controlada ({target_email}); estado da REC preservado."
            if ok
            else f"Falha no e-mail de HOMOLOGAÇÃO para {target_email}: {error_message}"
        ),
        metadata={"homologation": True, "provider_mode": "brevo_smtp", "recipient": target_email, "ok": ok},
        audit_description=f"E-mail controlado de homologação da REC {record.rec_id} ({'enviado' if ok else 'falhou'})",
    )
    if ok:
        return {
            "ok": True,
            "message": f"E-mail de HOMOLOGAÇÃO enviado via Brevo SMTP para {target_email}. O estado operacional da REC não foi alterado.",
        }
    return {"ok": False, "message": error_message or "Falha ao enviar o e-mail controlado de homologação."}
