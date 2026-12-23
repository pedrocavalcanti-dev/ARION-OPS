"""Central state transition, event logging, and audit helpers for Claro PBroker."""

from __future__ import annotations

from datetime import timedelta

from django.utils import timezone

from aplicativos.auditoria.services import AuditService, sanitize_metadata

from ..models import AUTOMATED_RESPONSIBLE_LABEL, ClaroPBrokerEvent, ClaroPBrokerRecord, ClaroPBrokerState


def record_pbroker_event(
    *,
    record: ClaroPBrokerRecord,
    action: str,
    previous_state: str = "",
    new_state: str = "",
    actor=None,
    actor_label: str = "",
    justification: str = "",
    metadata: dict | None = None,
    run=None,
    audit_category: str = "INTEGRATION",
    audit_description: str = "",
    audit_result: str = "SUCCESS",
    request=None,
    write_audit: bool = True,
) -> ClaroPBrokerEvent:
    safe_meta = sanitize_metadata(metadata or {})
    label = actor_label
    if not label:
        if actor and getattr(actor, "is_authenticated", False):
            label = actor.get_full_name() or actor.get_username()
        else:
            label = AUTOMATED_RESPONSIBLE_LABEL
    event = ClaroPBrokerEvent.objects.create(
        record=record,
        previous_state=previous_state or "",
        new_state=new_state or record.state,
        action=action,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        actor_label=str(label)[:150],
        justification=str(justification or "")[:2000],
        metadata=safe_meta,
        run=run,
    )
    if write_audit:
        AuditService.record(
            request=request,
            user=actor if getattr(actor, "is_authenticated", False) else None,
            category=audit_category,
            action=f"CLARO_PBROKER_{action.upper()}"[:100],
            module="Claro PBroker",
            description=audit_description or f"REC {record.rec_id}: {action}",
            obj=record,
            object_label=f"REC {record.rec_id}",
            result=audit_result,
            metadata={
                "rec_id": record.rec_id,
                "project": record.canonical_project,
                "previous_state": previous_state,
                "new_state": new_state or record.state,
                **safe_meta,
            },
        )
    return event


def compute_backoff_next_attempt(attempts: int, *, base_minutes: int = 2, max_minutes: int = 30):
    exponent = min(max(int(attempts or 1) - 1, 0), 5)
    delay = min(max_minutes, base_minutes * (2 ** exponent))
    return timezone.now() + timedelta(minutes=delay)


def mark_recoverable_or_intervention(
    *,
    record: ClaroPBrokerRecord,
    stage: str,
    error_message: str,
    error_code: str = "",
    max_retries: int = 3,
    force_intervention: bool = False,
    actor=None,
    run=None,
    metadata: dict | None = None,
) -> str:
    previous = record.state
    record.attempts = int(record.attempts or 0) + 1
    record.failed_stage = stage
    record.last_error = str(error_message or "")[:240]
    record.last_error_code = str(error_code or "")[:60]

    if force_intervention or record.attempts >= max(1, int(max_retries or 3)):
        record.state = ClaroPBrokerState.NEEDS_INTERVENTION
        record.next_attempt_at = None
        action = "NEEDS_INTERVENTION"
    else:
        record.state = ClaroPBrokerState.RECOVERABLE_FAILURE
        record.next_attempt_at = compute_backoff_next_attempt(record.attempts)
        action = "RECOVERABLE_FAILURE"

    record.save(update_fields=(
        "state",
        "failed_stage",
        "attempts",
        "next_attempt_at",
        "last_error",
        "last_error_code",
        "updated_at",
    ))
    record_pbroker_event(
        record=record,
        action=action,
        previous_state=previous,
        new_state=record.state,
        actor=actor,
        justification=record.last_error,
        metadata={
            "stage": stage,
            "error_code": record.last_error_code,
            "attempts": record.attempts,
            "next_attempt_at": record.next_attempt_at,
            **(metadata or {}),
        },
        run=run,
        audit_result="FAILED",
        audit_description=f"Falha na etapa {stage} da REC {record.rec_id}: {record.last_error}",
    )
    return record.state
