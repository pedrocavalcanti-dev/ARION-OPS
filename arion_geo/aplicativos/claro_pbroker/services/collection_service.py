"""Idempotent REC collection service for Claro PBroker."""

from __future__ import annotations

from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from ..clients.claro_portal import normalize_rec_item
from ..models import (
    ClaroPBrokerEmailConfig,
    ClaroPBrokerOrigin,
    ClaroPBrokerProject,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .config_service import effective_claro_pbroker_config
from .normalization import CLARO_OPERATOR_NAME, resolve_project_for_client
from .state_machine import record_pbroker_event


def _initial_state_for_new_record(
    *,
    has_external_ticket: bool,
    project_code: str,
    requires_confirmation: bool,
    operator_designation: str,
    claro_designation: str,
    cfg: dict[str, Any],
) -> tuple[str, str]:
    """Determine the safe initial operational state for a newly collected REC."""
    if has_external_ticket:
        return (
            ClaroPBrokerState.REGISTERED,
            "REC já coletada com chamado registrado no Portal Claro; envio de e-mail suprimido.",
        )

    missing_required = not str(operator_designation or "").strip() or not str(claro_designation or "").strip()
    if missing_required:
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            "Designação Claro ou BL ausente; aguardando revisão humana.",
        )

    if project_code == ClaroPBrokerProject.DIVERSOS and cfg.get("require_confirmation_diversos", True):
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            "Cliente não mapeado (Diversos); aguardando classificação/confirmação humana.",
        )

    if requires_confirmation or cfg.get("operation_mode") != "automatic":
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            "Modo manual ou regra do projeto exige confirmação humana antes do envio.",
        )

    email_cfg = ClaroPBrokerEmailConfig.objects.filter(project_code=project_code, active=True).first()
    if not email_cfg or not email_cfg.auto_send_enabled or not email_cfg.recipient_list():
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            "Projeto sem destinatários ativos ou sem envio automático habilitado; aguardando confirmação.",
        )

    return (
        ClaroPBrokerState.AWAITING_SEND,
        "REC coletada e validada; pronta para envio de solicitação de tratativa.",
    )


def persist_collected_recs(
    raw_items: list[dict[str, Any]],
    *,
    portal_client=None,
    integration=None,
    origin: str = ClaroPBrokerOrigin.AUTOMATIC,
    actor=None,
    actor_label: str = "worker",
    run=None,
) -> dict[str, Any]:
    """Idempotently persist collected Claro RECs.

    External calls (symptom lookup) happen BEFORE short per-record DB writes,
    so no MySQL transaction stays open during network/Playwright I/O.
    """
    cfg = effective_claro_pbroker_config(integration)
    existing_map = {
        rec_id: (state, ext_ticket, is_hist)
        for rec_id, state, ext_ticket, is_hist in ClaroPBrokerRecord.objects.values_list(
            "rec_id", "state", "operator_ticket_external", "is_historical_import",
        )
    }

    created_count = 0
    updated_count = 0
    unchanged_count = 0
    already_registered_count = 0
    errors: list[str] = []

    prepared_new: list[dict[str, Any]] = []
    prepared_updates: list[dict[str, Any]] = []
    seen_in_batch: set[str] = set()

    for raw in raw_items or []:
        if not isinstance(raw, dict):
            continue
        rec_id = str(raw.get("num_recup", "") or "").strip()
        if not rec_id or rec_id in seen_in_batch:
            continue
        seen_in_batch.add(rec_id)

        external_ticket = str(raw.get("chamado_operadora", "") or "").strip()
        if rec_id in existing_map:
            existing_state, saved_external, _is_hist = existing_map[rec_id]
            if external_ticket and external_ticket != (saved_external or "").strip():
                prepared_updates.append({
                    "rec_id": rec_id,
                    "operator_ticket_external": external_ticket,
                    "previous_state": existing_state,
                })
            else:
                unchanged_count += 1
            continue

        full_symptom = ""
        if portal_client is not None:
            full_symptom = portal_client.extract_full_symptom(
                rec_id,
                fallback_symptom=str(raw.get("sintoma", "") or ""),
            )
        normalized = normalize_rec_item(raw, full_symptom=full_symptom)
        if normalized is None:
            continue
        prepared_new.append(normalized)

    now = timezone.now()
    is_sim = bool(cfg.get("simulation_mode", True))
    for item in prepared_new:
        resolved = resolve_project_for_client(item["client_raw"])
        initial_state, reason = _initial_state_for_new_record(
            has_external_ticket=bool(item["operator_ticket_external"]),
            project_code=resolved["project_code"],
            requires_confirmation=resolved["requires_confirmation"],
            operator_designation=item["operator_designation"],
            claro_designation=item["claro_designation"],
            cfg=cfg,
        )
        payload_meta = dict(item["claro_payload_meta"] or {})
        if is_sim:
            payload_meta["simulated"] = True
        try:
            with transaction.atomic():
                obj, created = ClaroPBrokerRecord.objects.get_or_create(
                    rec_id=item["rec_id"],
                    defaults={
                        "recovery_number": item["recovery_number"],
                        "client_raw": item["client_raw"][:150],
                        "claro_designation": item["claro_designation"][:150],
                        "operator_designation": item["operator_designation"][:150],
                        "symptom": item["symptom"],
                        "interface_status": item["interface_status"][:40],
                        "equipment_status": item["equipment_status"][:40],
                        "operator_ticket_external": item["operator_ticket_external"][:80],
                        "portal_opened_at": item["portal_opened_at"],
                        "operator_registered_at": item["operator_registered_at"],
                        "portal_updated_at": item["portal_updated_at"],
                        "claro_payload_meta": payload_meta,
                        "operator_name": CLARO_OPERATOR_NAME,
                        "project_code": resolved["project_code"],
                        "canonical_project": resolved["canonical_project"],
                        "state": initial_state,
                        "collected_at": now,
                        "registered_at": now if initial_state == ClaroPBrokerState.REGISTERED else None,
                        "origin_collect": origin,
                        "collected_by_label": actor_label[:150],
                        "owner": actor if getattr(actor, "is_authenticated", False) else None,
                        "legacy_source": "simulation" if is_sim else "",
                    },
                )
                if created:
                    created_count += 1
                    if initial_state == ClaroPBrokerState.REGISTERED:
                        already_registered_count += 1
                    record_pbroker_event(
                        record=obj,
                        action="COLLECTED",
                        previous_state="",
                        new_state=initial_state,
                        actor=actor,
                        actor_label=actor_label,
                        justification=reason,
                        metadata={
                            "origin": origin,
                            "already_registered_external": bool(item["operator_ticket_external"]),
                            "matched_alias": resolved["matched_alias"],
                        },
                        run=run,
                        audit_description=f"REC {obj.rec_id} coletada ({obj.get_state_display()})",
                    )
                else:
                    unchanged_count += 1
        except IntegrityError:
            unchanged_count += 1
        except Exception as exc:
            errors.append(f"Falha ao persistir REC {item['rec_id']}: {type(exc).__name__}")

    for upd in prepared_updates:
        try:
            with transaction.atomic():
                rec = ClaroPBrokerRecord.objects.select_for_update().get(rec_id=upd["rec_id"])
                previous = rec.state
                rec.operator_ticket_external = upd["operator_ticket_external"][:80]
                if rec.state not in {ClaroPBrokerState.REGISTERED, ClaroPBrokerState.DISCARDED}:
                    rec.state = ClaroPBrokerState.REGISTERED
                    rec.registered_at = rec.registered_at or now
                    rec.last_error = ""
                    rec.last_error_code = ""
                    rec.next_attempt_at = None
                rec.save(update_fields=(
                    "operator_ticket_external",
                    "state",
                    "registered_at",
                    "last_error",
                    "last_error_code",
                    "next_attempt_at",
                    "updated_at",
                ))
                updated_count += 1
                record_pbroker_event(
                    record=rec,
                    action="EXTERNAL_TICKET_DETECTED",
                    previous_state=previous,
                    new_state=rec.state,
                    actor=actor,
                    actor_label=actor_label,
                    justification=f"Chamado {rec.operator_ticket_external} detectado já registrado no Portal Claro.",
                    metadata={"operator_ticket_external": rec.operator_ticket_external},
                    run=run,
                    audit_description=f"REC {rec.rec_id} reconciliada com chamado externo {rec.operator_ticket_external}",
                )
        except Exception as exc:
            errors.append(f"Falha ao atualizar REC {upd['rec_id']}: {type(exc).__name__}")

    return {
        "found": len(seen_in_batch),
        "created": created_count,
        "updated": updated_count,
        "unchanged": unchanged_count,
        "already_registered": already_registered_count,
        "errors": errors,
    }
