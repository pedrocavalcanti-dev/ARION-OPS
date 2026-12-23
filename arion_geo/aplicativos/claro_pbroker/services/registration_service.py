"""Safe, verifiable ticket registration service for Claro PBroker.

Implements pre-submit state check, conflict detection, mandatory 18-field
validation, post-submit confirmation query, and indeterminate reconciliation.
"""

from __future__ import annotations

from datetime import timezone as dt_timezone
import uuid
from typing import Any

from django.db import transaction
from django.utils import timezone

from ..clients.claro_portal import (
    ClaroPBrokerAuthError,
    ClaroPBrokerDisabledError,
    ClaroPBrokerError,
    ClaroPBrokerTimeoutError,
    ClaroPBrokerUnavailableError,
    ClaroPBrokerUncertainSubmitError,
    ClaroPBrokerValidationError,
    SimulatedClaroPortalClient,
    build_registration_payload,
    validate_registration_payload,
)
from ..models import ClaroPBrokerRecord, ClaroPBrokerState
from .config_service import (
    build_claro_portal_client,
    effective_claro_pbroker_config,
    get_claro_pbroker_integration,
)
from .eligibility import evaluate_record_eligibility
from .state_machine import mark_recoverable_or_intervention, record_pbroker_event


def register_ticket_on_claro(
    record: ClaroPBrokerRecord,
    *,
    portal_client=None,
    integration=None,
    actor=None,
    request=None,
    run=None,
) -> dict[str, Any]:
    """Verify current Claro state, submit Ticket#, and confirm post-submit result."""
    target_integration = integration or get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(target_integration)

    # 1. Pre-flight local validation & lock check
    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
        if locked.is_historical_import:
            return {"ok": False, "status": "blocked_historical", "message": "Registro histórico importado não executa escrita na Claro."}
        if locked.is_simulated and not cfg["simulation_mode"] and not isinstance(portal_client, SimulatedClaroPortalClient):
            return {
                "ok": False,
                "status": "blocked_simulated_real",
                "message": "Registro simulado/homologação isolado: registro externo real no Portal Claro é permanentemente bloqueado.",
            }
        if cfg["operation_mode"] == "manual" and actor is None and not cfg["simulation_mode"]:
            return {
                "ok": False,
                "status": "manual_approval_required",
                "message": "Modo manual ativo: aprovação humana explícita é obrigatória antes de registrar na Claro.",
            }
        if locked.state == ClaroPBrokerState.DISCARDED:
            return {"ok": False, "status": "blocked_discarded", "message": "REC cancelada não pode ser registrada."}
        if locked.state == ClaroPBrokerState.REGISTERED:
            return {"ok": True, "status": "already_registered", "record": locked}

        from .closed_monitor import is_rec_confirmed_closed_in_mirror, reconcile_active_pbroker_records_with_closed

        closed_mirror = is_rec_confirmed_closed_in_mirror(locked.rec_id)
        if closed_mirror is not None:
            reconcile_active_pbroker_records_with_closed(rec_ids=[locked.rec_id])
            return {
                "ok": False,
                "status": "blocked_origin_closed",
                "message": f"Registro bloqueado: REC {locked.rec_id} já consta confirmadamente encerrada (status F) no Portal Claro.",
            }
        eligibility = evaluate_record_eligibility(locked, check_cmdb=False)
        if locked.state == ClaroPBrokerState.BLOCKED_DESIGNATION or not eligibility.eligible:
            previous_blocked = locked.state
            locked.state = ClaroPBrokerState.BLOCKED_DESIGNATION
            locked.last_error = eligibility.reason[:240]
            locked.last_error_code = "designation_ineligible"
            locked.next_attempt_at = None
            locked.save(update_fields=("state", "last_error", "last_error_code", "next_attempt_at", "updated_at"))
            record_pbroker_event(
                record=locked,
                action="REGISTER_BLOCKED_DESIGNATION",
                previous_state=previous_blocked,
                new_state=locked.state,
                actor=actor,
                request=request,
                run=run,
                justification=eligibility.reason,
                metadata={
                    "normalized_designation": eligibility.normalized_designation,
                    "reason_code": eligibility.reason_code,
                },
                audit_result="FAILED",
                audit_description=f"Registro na Claro bloqueado para REC {locked.rec_id}: designação fora do padrão",
            )
            return {"ok": False, "status": "blocked_ineligible_designation", "message": eligibility.reason}
        ticket_otrs = str(locked.otrs_ticket_number or "").strip()
        if not ticket_otrs:
            return {"ok": False, "status": "missing_otrs_ticket", "message": "Ticket OTRS ainda não foi localizado para esta REC."}
        meta = locked.claro_payload_meta if isinstance(locked.claro_payload_meta, dict) else {}
        corr = meta.get("otrs_correlation") if isinstance(meta.get("otrs_correlation"), dict) else {}
        corr_status = str(corr.get("status") or "").strip()
        corr_mode = str(corr.get("mode") or "").strip()
        candidates_list = locked.otrs_candidates if isinstance(locked.otrs_candidates, list) else []
        if corr_status in {"ambiguous", "divergent_or_unconfirmed"} or (
            len(candidates_list) > 1 and corr_mode != "manual"
        ):
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                error_message=(
                    "Registro na Claro bloqueado: correlação OTRS não está confirmada como inequívoca "
                    "(candidatos ambíguos ou divergentes pendentes de reconciliação humana)."
                ),
                error_code="otrs_correlation_not_unequivocal",
                force_intervention=True,
                actor=actor,
                run=run,
                metadata={"correlation_status": corr_status, "candidates_count": len(candidates_list)},
            )
            return {
                "ok": False,
                "status": "correlation_not_unequivocal",
                "message": "Registro bloqueado: confirme manualmente o Ticket# OTRS antes de preencher na Claro.",
            }
        rec_snapshot_id = locked.recovery_number or locked.rec_id
        previous_state = locked.state

    own_client = portal_client is None
    client = build_claro_portal_client(target_integration, client_override=portal_client)

    try:
        if own_client:
            client.__enter__()

        # 2. Pre-submit live check on Claro (no DB transaction held open!)
        try:
            current_detail = client.get_rec_detail(rec_snapshot_id)
        except (ClaroPBrokerTimeoutError, ClaroPBrokerUnavailableError, ClaroPBrokerAuthError) as exc:
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                    error_message=exc.safe_message,
                    error_code=exc.error_code or "pre_check_failed",
                    max_retries=cfg["max_retries"],
                    actor=actor,
                    run=run,
                )
            return {"ok": False, "status": "recoverable_error", "message": exc.safe_message}
        except ClaroPBrokerDisabledError as exc:
            return {"ok": False, "status": "disabled", "message": exc.safe_message}

        existing_external = str((current_detail or {}).get("chamado_operadora", "") or "").strip()
        if existing_external:
            if existing_external == ticket_otrs:
                # Idempotent confirmation: already registered with the exact same OTRS ticket!
                return _finalize_registered(
                    record_pk=record.pk,
                    previous_state=previous_state,
                    ticket_otrs=ticket_otrs,
                    operation_key=f"REG-CONFIRMED-{rec_snapshot_id}",
                    registration_source="origin_preexisting",
                    actor=actor,
                    request=request,
                    run=run,
                    justification=f"Ticket {ticket_otrs} já constava confirmado no Portal Claro; registro confirmado na origem sem repetir POST.",
                    simulated=cfg["simulation_mode"],
                )
            # Conflict! Never overwrite silently!
            now_utc = timezone.now().astimezone(dt_timezone.utc)
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                meta_upd = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
                meta_upd["registration_confirmation"] = {
                    "source": "divergence",
                    "expected_otrs_ticket": ticket_otrs,
                    "origin_external_ticket": existing_external,
                    "detected_at_utc": now_utc.isoformat(),
                }
                locked.operator_ticket_external = existing_external[:80]
                locked.claro_payload_meta = meta_upd
                locked.save(update_fields=("operator_ticket_external", "claro_payload_meta", "updated_at"))
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                    error_message=(
                        f"Divergência de registro: Portal Claro já possui chamado {existing_external}, "
                        f"diferente do Ticket OTRS {ticket_otrs}. Sobrescrita automática bloqueada."
                    ),
                    error_code="claro_ticket_conflict",
                    force_intervention=True,
                    actor=actor,
                    run=run,
                    metadata={"existing_external": existing_external, "expected_ticket_otrs": ticket_otrs},
                )
            return {
                "ok": False,
                "status": "conflict",
                "message": f"Divergência: Claro já possui {existing_external} (Ticket OTRS {ticket_otrs}). Sobrescrita bloqueada.",
            }

        # 3. Validate registration payload locally before transitioning to REGISTERING
        payload_preview = build_registration_payload(
            record,
            ticket_otrs,
            api_data=current_detail,
            operator_name=getattr(client, "_session_user_name", ""),
            company=getattr(client, "_session_company", ""),
        )
        missing_fields = validate_registration_payload(payload_preview)
        if missing_fields:
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                    error_message=f"Campos obrigatórios ausentes antes da submissão: {', '.join(missing_fields)}.",
                    error_code="missing_payload_fields",
                    force_intervention=True,
                    actor=actor,
                    run=run,
                    metadata={"missing_fields": missing_fields},
                )
            return {"ok": False, "status": "validation_error", "message": f"Campos ausentes: {', '.join(missing_fields)}"}

        # 4. Mark transient state REGISTERING (short transaction)
        op_key = f"REG-{rec_snapshot_id}-{uuid.uuid4().hex[:10].upper()}"
        with transaction.atomic():
            locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
            locked.state = ClaroPBrokerState.REGISTERING
            locked.save(update_fields=("state", "updated_at"))
            record_pbroker_event(
                record=locked,
                action="REGISTERING_STARTED",
                previous_state=previous_state,
                new_state=ClaroPBrokerState.REGISTERING,
                actor=actor,
                justification=f"Submetendo Ticket OTRS {ticket_otrs} ao Portal Claro ({'simulação' if cfg['simulation_mode'] else 'real'}).",
                metadata={"ticket_otrs": ticket_otrs, "operation_key": op_key, "simulated": cfg["simulation_mode"]},
                run=run,
                write_audit=False,
            )

        # 5. Execute POST /api/tickets/edit/ outside any DB transaction
        try:
            client.register_ticket(record, ticket_otrs, api_data=current_detail)
        except ClaroPBrokerValidationError as exc:
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                    error_message=exc.safe_message,
                    error_code=exc.error_code or "http_422",
                    force_intervention=True,
                    actor=actor,
                    run=run,
                    metadata={"claro_diagnostic": exc.diagnostic_meta} if exc.diagnostic_meta else None,
                )
            return {"ok": False, "status": "validation_error", "message": exc.safe_message}
        except ClaroPBrokerUnavailableError as exc:
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                    error_message=exc.safe_message,
                    error_code=exc.error_code or "http_503",
                    max_retries=cfg["max_retries"],
                    actor=actor,
                    run=run,
                    metadata={"claro_diagnostic": exc.diagnostic_meta} if exc.diagnostic_meta else None,
                )
            return {"ok": False, "status": "recoverable_error", "message": exc.safe_message}
        except ClaroPBrokerUncertainSubmitError as exc:
            # Attempt a read-only reconciliation check immediately; if unconfirmed, route to human reconciliation!
            confirmed, observed_external = _verify_post_submit(client, rec_snapshot_id, ticket_otrs)
            if confirmed:
                return _finalize_registered(
                    record_pk=record.pk,
                    previous_state=ClaroPBrokerState.REGISTERING,
                    ticket_otrs=ticket_otrs,
                    operation_key=op_key,
                    registration_source="arion_confirmed",
                    actor=actor,
                    request=request,
                    run=run,
                    justification=f"Submissão teve resposta incerta, porém releitura confirmou Ticket {ticket_otrs} na Claro.",
                    simulated=cfg["simulation_mode"],
                )
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                    error_message=exc.safe_message,
                    error_code=exc.error_code or "post_submit_uncertain",
                    force_intervention=True,
                    actor=actor,
                    run=run,
                    metadata={
                        "ticket_otrs": ticket_otrs,
                        "operation_key": op_key,
                        "observed_external": observed_external,
                        **({"claro_diagnostic": exc.diagnostic_meta} if exc.diagnostic_meta else {}),
                    },
                )
            return {"ok": False, "status": "uncertain", "message": exc.safe_message}
        except ClaroPBrokerError as exc:
            # Re-read Claro before failing on HTTP 500 or non-200 in case the write committed server-side
            confirmed, observed_external = _verify_post_submit(client, rec_snapshot_id, ticket_otrs)
            if confirmed:
                return _finalize_registered(
                    record_pk=record.pk,
                    previous_state=ClaroPBrokerState.REGISTERING,
                    ticket_otrs=ticket_otrs,
                    operation_key=op_key,
                    registration_source="arion_confirmed",
                    actor=actor,
                    request=request,
                    run=run,
                    justification=(
                        f"Portal Claro retornou {exc.error_code or 'erro HTTP'}, porém a releitura confirmou "
                        f"o Ticket OTRS {ticket_otrs} gravado na origem."
                    ),
                    simulated=cfg["simulation_mode"],
                )
            if observed_external and observed_external != ticket_otrs:
                now_utc = timezone.now().astimezone(dt_timezone.utc)
                with transaction.atomic():
                    locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                    meta_upd = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
                    meta_upd["registration_confirmation"] = {
                        "source": "divergence",
                        "expected_otrs_ticket": ticket_otrs,
                        "origin_external_ticket": observed_external,
                        "detected_at_utc": now_utc.isoformat(),
                    }
                    locked.operator_ticket_external = observed_external[:80]
                    locked.claro_payload_meta = meta_upd
                    locked.save(update_fields=("operator_ticket_external", "claro_payload_meta", "updated_at"))
                    mark_recoverable_or_intervention(
                        record=locked,
                        stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                        error_message=(
                            f"Divergência detectada na releitura após {exc.error_code or 'erro'}: "
                            f"Portal Claro possui chamado {observed_external}, diferente do Ticket OTRS {ticket_otrs}."
                        ),
                        error_code="claro_ticket_conflict",
                        force_intervention=True,
                        actor=actor,
                        run=run,
                        metadata={
                            "existing_external": observed_external,
                            "expected_ticket_otrs": ticket_otrs,
                            **({"claro_diagnostic": exc.diagnostic_meta} if exc.diagnostic_meta else {}),
                        },
                    )
                return {
                    "ok": False,
                    "status": "conflict",
                    "message": f"Divergência: Claro possui {observed_external} (Ticket OTRS {ticket_otrs}).",
                }
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                    error_message=exc.safe_message,
                    error_code=exc.error_code or "claro_error",
                    max_retries=cfg["max_retries"],
                    actor=actor,
                    run=run,
                    metadata={"claro_diagnostic": exc.diagnostic_meta} if exc.diagnostic_meta else None,
                )
            return {"ok": False, "status": "error", "message": exc.safe_message}

        # 6. Post-submit verification query: ONLY mark REGISTERED after verifiable confirmation!
        confirmed, observed_external = _verify_post_submit(client, rec_snapshot_id, ticket_otrs)
        if not confirmed:
            with transaction.atomic():
                locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
                if observed_external and observed_external != ticket_otrs:
                    meta_upd = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
                    meta_upd["registration_confirmation"] = {
                        "source": "divergence",
                        "expected_otrs_ticket": ticket_otrs,
                        "origin_external_ticket": observed_external,
                        "detected_at_utc": timezone.now().astimezone(dt_timezone.utc).isoformat(),
                    }
                    locked.operator_ticket_external = observed_external[:80]
                    locked.claro_payload_meta = meta_upd
                    locked.save(update_fields=("operator_ticket_external", "claro_payload_meta", "updated_at"))
                    mark_recoverable_or_intervention(
                        record=locked,
                        stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                        error_message=(
                            f"Divergência após submissão: releitura da Claro retornou chamado {observed_external}, "
                            f"diferente do Ticket OTRS {ticket_otrs}. Intervenção humana necessária."
                        ),
                        error_code="claro_ticket_conflict",
                        force_intervention=True,
                        actor=actor,
                        run=run,
                        metadata={
                            "existing_external": observed_external,
                            "expected_ticket_otrs": ticket_otrs,
                            "operation_key": op_key,
                        },
                    )
                    return {"ok": False, "status": "conflict", "message": f"Divergência: Claro retornou {observed_external}."}
                mark_recoverable_or_intervention(
                    record=locked,
                    stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                    error_message="Submissão aceita, mas a releitura da Claro não confirmou o Ticket OTRS gravado; reconciliação necessária.",
                    error_code="post_submit_unconfirmed",
                    force_intervention=True,
                    actor=actor,
                    run=run,
                    metadata={"ticket_otrs": ticket_otrs, "operation_key": op_key, "observed_external": observed_external},
                )
            return {"ok": False, "status": "unconfirmed", "message": "Registro não confirmado na consulta posterior à Claro."}

        return _finalize_registered(
            record_pk=record.pk,
            previous_state=ClaroPBrokerState.REGISTERING,
            ticket_otrs=ticket_otrs,
            operation_key=op_key,
            registration_source="arion_confirmed",
            actor=actor,
            request=request,
            run=run,
            justification=f"Ticket OTRS {ticket_otrs} submetido pelo ARION OPS e confirmado na releitura do Portal Claro.",
            simulated=cfg["simulation_mode"],
        )
    finally:
        if own_client:
            client.close()


def _verify_post_submit(client, rec_id: str, expected_ticket: str) -> tuple[bool, str]:
    try:
        detail = client.get_rec_detail(rec_id)
    except ClaroPBrokerError:
        return False, ""
    if not isinstance(detail, dict):
        return False, ""
    saved = str(detail.get("chamado_operadora", "") or "").strip()
    return saved == str(expected_ticket).strip(), saved


def _finalize_registered(
    *,
    record_pk: int,
    previous_state: str,
    ticket_otrs: str,
    operation_key: str,
    registration_source: str = "arion_confirmed",
    actor=None,
    request=None,
    run=None,
    justification: str = "",
    simulated: bool = False,
) -> dict[str, Any]:
    now = timezone.now().astimezone(dt_timezone.utc)
    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record_pk)
        meta_upd = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
        meta_upd["registration_confirmation"] = {
            "source": registration_source,
            "ticket_otrs": ticket_otrs,
            "origin_external_ticket": ticket_otrs,
            "confirmed_at_utc": now.isoformat(),
            "operation_key": operation_key[:80],
            "verified_by_reread": True,
            "submitted_by_arion": registration_source == "arion_confirmed",
            "simulated": simulated,
        }
        locked.operator_ticket_external = ticket_otrs[:80]
        locked.state = ClaroPBrokerState.REGISTERED
        locked.registered_at = now
        locked.failed_stage = ClaroPBrokerRecord.FailedStage.NONE
        locked.last_error = ""
        locked.last_error_code = ""
        locked.next_attempt_at = None
        locked.claro_payload_meta = meta_upd
        if not locked.registration_operation_key:
            locked.registration_operation_key = operation_key[:80]
        locked.save(update_fields=(
            "operator_ticket_external",
            "state",
            "registered_at",
            "failed_stage",
            "last_error",
            "last_error_code",
            "next_attempt_at",
            "claro_payload_meta",
            "registration_operation_key",
            "updated_at",
        ))
        record_pbroker_event(
            record=locked,
            action="REGISTERED_SIMULATED" if simulated else ("REGISTERED" if registration_source == "arion_confirmed" else "ORIGIN_TICKET_CONFIRMED"),
            previous_state=previous_state,
            new_state=ClaroPBrokerState.REGISTERED,
            actor=actor,
            justification=justification,
            metadata={
                "ticket_otrs": ticket_otrs,
                "operation_key": locked.registration_operation_key,
                "registration_source": registration_source,
                "simulated": simulated,
            },
            run=run,
            request=request,
            audit_description=f"REC {locked.rec_id} confirmada na Claro com Ticket {ticket_otrs} ({registration_source})",
        )
    return {"ok": True, "status": "registered", "record": locked}
