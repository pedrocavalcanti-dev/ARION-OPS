"""Idempotent REC collection service for Claro PBroker."""

from __future__ import annotations

from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone

from ..clients.claro_portal import normalize_rec_item
from ..models import (
    AUTOMATED_RESPONSIBLE_LABEL,
    ClaroPBrokerEmailConfig,
    ClaroPBrokerEmailDispatch,
    ClaroPBrokerOrigin,
    ClaroPBrokerProject,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .config_service import effective_claro_pbroker_config
from .eligibility import DesignationEligibilityResult, evaluate_designation_eligibility
from .normalization import CLARO_OPERATOR_NAME, resolve_project_for_client
from .state_machine import mark_recoverable_or_intervention, record_pbroker_event


def _initial_state_for_new_record(
    *,
    has_external_ticket: bool,
    project_code: str,
    requires_confirmation: bool,
    operator_designation: str,
    claro_designation: str,
    eligibility: DesignationEligibilityResult,
    cfg: dict[str, Any],
) -> tuple[str, str]:
    """Determine the safe initial operational state for a newly collected REC."""
    if has_external_ticket:
        return (
            ClaroPBrokerState.REGISTERED,
            "REC já coletada com chamado registrado no Portal Claro; envio de e-mail suprimido.",
        )

    if not eligibility.eligible:
        return (
            ClaroPBrokerState.BLOCKED_DESIGNATION,
            eligibility.reason,
        )

    missing_required = not str(operator_designation or "").strip() or not str(claro_designation or "").strip()
    if missing_required:
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            "Designação Claro ou BL ausente; aguardando revisão humana.",
        )

    if eligibility.requires_human_review:
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            eligibility.human_review_reason or "Vínculo operacional no CMDB requer confirmação humana.",
        )

    if project_code == ClaroPBrokerProject.DIVERSOS:
        if cfg.get("require_confirmation_diversos", True):
            return (
                ClaroPBrokerState.AWAITING_CONFIRMATION,
                "Cliente não mapeado (Diversos); aguardando classificação/confirmação humana.",
            )
    elif requires_confirmation:
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            "Regra do projeto exige confirmação humana antes do envio.",
        )

    if cfg.get("operation_mode") != "automatic":
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            "Modo manual ativo; aguardando confirmação humana antes do envio.",
        )

    email_cfg = ClaroPBrokerEmailConfig.objects.filter(project_code=project_code, active=True).first()
    if not email_cfg or not email_cfg.auto_send_enabled or not email_cfg.recipient_list():
        return (
            ClaroPBrokerState.AWAITING_CONFIRMATION,
            "Projeto sem destinatários ativos ou sem envio automático habilitado; aguardando confirmação.",
        )

    return (
        ClaroPBrokerState.AWAITING_SEND,
        "REC coletada e validada; pronta para envio automático de solicitação de tratativa.",
    )


def _merge_origin_meta(existing_meta: Any, incoming_meta: dict[str, Any] | None) -> dict[str, Any]:
    merged = dict(existing_meta) if isinstance(existing_meta, dict) else {}
    for key in (
        "cf_tm",
        "item_rec",
        "iten_rec",
        "num_bilhete_item_ot",
        "operadora",
        "operador",
        "designacao_acesso",
        "acesso_lp_claro",
    ):
        if incoming_meta and key in incoming_meta and incoming_meta[key] not in (None, ""):
            merged[key] = incoming_meta[key]
    return merged


def _pre_check_otrs_for_updated_rec(
    record: ClaroPBrokerRecord,
    *,
    new_operator_designation: str,
    cfg: dict[str, Any],
    otrs_client=None,
):
    """Read-only OTRS check after a Claro origin designation correction (runs outside DB tx)."""
    from aplicativos.integracoes.clients.factory import configured_otrs_client, otrs_configuration_notice
    from aplicativos.integracoes.models import Integration as CoreIntegration
    from .otrs_locator import classify_otrs_candidates, compute_pre_send_window

    now_utc = timezone.now()
    since_utc, until_utc = compute_pre_send_window(record, now=now_utc)
    raw_rows = None
    try:
        if otrs_client is not None:
            raw_rows = otrs_client.find_pbroker_tickets(
                rec_id=record.rec_id,
                since=since_utc,
                until=until_utc,
                limit=25,
            )
        elif not cfg.get("simulation_mode", True) and not record.is_simulated:
            otrs_integ = CoreIntegration.objects.filter(key=CoreIntegration.Key.OTRS).first()
            if otrs_integ and not otrs_configuration_notice(otrs_integ):
                raw_rows = configured_otrs_client(otrs_integ).find_pbroker_tickets(
                    rec_id=record.rec_id,
                    since=since_utc,
                    until=until_utc,
                    limit=25,
                )
    except Exception:
        return None

    if raw_rows is None:
        return ("none", None, [], "", since_utc, until_utc)
    decision, chosen, candidates, reason = classify_otrs_candidates(
        raw_rows,
        rec_id=record.rec_id,
        bl_dados=new_operator_designation,
        sender_hint=cfg.get("email_sender_hint", "arion"),
        since=since_utc,
        until=until_utc,
    )
    return (decision, chosen, candidates, reason, since_utc, until_utc)


def persist_collected_recs(
    raw_items: list[dict[str, Any]],
    *,
    portal_client=None,
    otrs_client=None,
    integration=None,
    origin: str = ClaroPBrokerOrigin.AUTOMATIC,
    actor=None,
    actor_label: str = AUTOMATED_RESPONSIBLE_LABEL,
    run=None,
) -> dict[str, Any]:
    """Idempotently persist collected Claro RECs and reconcile updates on existing RECs.

    External calls (symptom lookup, OTRS pre-check) happen BEFORE short per-record DB writes,
    so no MySQL transaction stays open during network/Playwright I/O.
    """
    cfg = effective_claro_pbroker_config(integration)
    existing_map: dict[str, dict[str, Any]] = {}
    for row in ClaroPBrokerRecord.objects.values(
        "pk",
        "rec_id",
        "state",
        "operator_ticket_external",
        "otrs_ticket_number",
        "operator_designation",
        "claro_designation",
        "client_raw",
        "is_historical_import",
        "last_error_code",
        "legacy_source",
        "project_code",
        "claro_payload_meta",
        "email_sent_at",
    ):
        existing_map[row["rec_id"]] = row

    created_count = 0
    updated_count = 0
    unchanged_count = 0
    already_registered_count = 0
    blocked_count = 0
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

        if rec_id in existing_map:
            existing = existing_map[rec_id]
            if existing["is_historical_import"]:
                unchanged_count += 1
                continue
            normalized_existing = normalize_rec_item(raw)
            if normalized_existing is None:
                unchanged_count += 1
                continue

            ext_ticket = normalized_existing["operator_ticket_external"]
            saved_ext = str(existing["operator_ticket_external"] or "").strip()
            saved_otrs = str(existing["otrs_ticket_number"] or "").strip()
            existing_state = existing["state"]
            is_terminal = existing_state in {ClaroPBrokerState.REGISTERED, ClaroPBrokerState.DISCARDED}
            is_sim_record = (
                existing["legacy_source"] == "simulation"
                or rec_id.upper().startswith("SIM-")
            )

            has_divergence = bool(ext_ticket and saved_otrs and ext_ticket != saved_otrs)
            divergence_needs_fix = has_divergence and (
                saved_ext != ext_ticket
                or existing_state != ClaroPBrokerState.NEEDS_INTERVENTION
                or existing["last_error_code"] != "claro_ticket_conflict"
            )
            ext_ticket_needs_confirm = (
                bool(ext_ticket)
                and not has_divergence
                and (ext_ticket != saved_ext or not is_terminal)
            )
            designation_changed = (
                not is_terminal
                and normalized_existing["operator_designation"].strip().upper()
                != str(existing["operator_designation"] or "").strip().upper()
            )
            can_auto_promote = (
                existing_state == ClaroPBrokerState.AWAITING_CONFIRMATION
                and cfg.get("operation_mode") == "automatic"
                and not ext_ticket
                and not saved_otrs
                and existing["email_sent_at"] is None
                and not is_sim_record
            )
            existing_meta = existing["claro_payload_meta"] if isinstance(existing["claro_payload_meta"], dict) else {}
            incoming_meta = normalized_existing["claro_payload_meta"] or {}
            meta_needs_refresh = (
                not is_terminal
                and (
                    normalized_existing["claro_designation"] != str(existing["claro_designation"] or "")
                    or normalized_existing["client_raw"] != str(existing["client_raw"] or "")
                    or existing_meta.get("item_rec") != incoming_meta.get("item_rec")
                    or existing_meta.get("operadora") != incoming_meta.get("operadora")
                    or existing_meta.get("cf_tm") != incoming_meta.get("cf_tm")
                )
            )

            if (
                divergence_needs_fix
                or ext_ticket_needs_confirm
                or designation_changed
                or can_auto_promote
                or meta_needs_refresh
            ):
                prepared_updates.append({
                    "pk": existing["pk"],
                    "rec_id": rec_id,
                    "normalized": normalized_existing,
                    "has_divergence": has_divergence,
                    "divergence_needs_fix": divergence_needs_fix,
                    "ext_ticket_needs_confirm": ext_ticket_needs_confirm,
                    "designation_changed": designation_changed,
                    "can_auto_promote": can_auto_promote,
                    "meta_needs_refresh": meta_needs_refresh,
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
        eligibility = evaluate_designation_eligibility(
            item["operator_designation"],
            claro_designation=item["claro_designation"],
            check_cmdb=True,
        )
        initial_state, reason = _initial_state_for_new_record(
            has_external_ticket=bool(item["operator_ticket_external"]),
            project_code=resolved["project_code"],
            requires_confirmation=resolved["requires_confirmation"],
            operator_designation=item["operator_designation"],
            claro_designation=item["claro_designation"],
            eligibility=eligibility,
            cfg=cfg,
        )
        payload_meta = dict(item["claro_payload_meta"] or {})
        payload_meta["eligibility"] = eligibility.to_meta_dict()
        if item["operator_ticket_external"]:
            payload_meta["registration_confirmation"] = {
                "source": "origin_preexisting",
                "origin_external_ticket": item["operator_ticket_external"],
                "confirmed_at_utc": now.isoformat(),
                "submitted_by_arion": False,
            }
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
                        "last_error": eligibility.reason[:240] if initial_state == ClaroPBrokerState.BLOCKED_DESIGNATION else "",
                        "last_error_code": "designation_ineligible" if initial_state == ClaroPBrokerState.BLOCKED_DESIGNATION else "",
                        "legacy_source": "simulation" if is_sim else "",
                    },
                )
                if created:
                    created_count += 1
                    if initial_state == ClaroPBrokerState.REGISTERED:
                        already_registered_count += 1
                    elif initial_state == ClaroPBrokerState.BLOCKED_DESIGNATION:
                        blocked_count += 1
                    record_pbroker_event(
                        record=obj,
                        action="COLLECTED_BLOCKED" if initial_state == ClaroPBrokerState.BLOCKED_DESIGNATION else "COLLECTED",
                        previous_state="",
                        new_state=initial_state,
                        actor=actor,
                        actor_label=actor_label,
                        justification=reason,
                        metadata={
                            "origin": origin,
                            "already_registered_external": bool(item["operator_ticket_external"]),
                            "matched_alias": resolved["matched_alias"],
                            "eligibility_eligible": eligibility.eligible,
                            "eligibility_pattern": eligibility.matched_pattern,
                            "eligibility_reason_code": eligibility.reason_code,
                            "cmdb_status": eligibility.cmdb_status,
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
        item = upd["normalized"]
        try:
            # 1. Divergence between OTRS ticket and Claro external ticket -> NEVER mark REGISTERED, NEVER overwrite!
            if upd["divergence_needs_fix"]:
                ext_ticket = item["operator_ticket_external"][:80]
                with transaction.atomic():
                    rec = ClaroPBrokerRecord.objects.select_for_update().get(pk=upd["pk"])
                    previous = rec.state
                    otrs_tn = str(rec.otrs_ticket_number or "").strip()
                    meta = _merge_origin_meta(rec.claro_payload_meta, item["claro_payload_meta"])
                    meta["registration_confirmation"] = {
                        "source": "divergence",
                        "expected_otrs_ticket": otrs_tn,
                        "origin_external_ticket": ext_ticket,
                        "detected_at_utc": now.isoformat(),
                        "submitted_by_arion": False,
                    }
                    rec.operator_ticket_external = ext_ticket
                    rec.state = ClaroPBrokerState.NEEDS_INTERVENTION
                    rec.failed_stage = ClaroPBrokerRecord.FailedStage.REGISTER
                    rec.last_error = (
                        f"Divergência de registro: Ticket OTRS {otrs_tn} difere do chamado {ext_ticket} "
                        "registrado no Portal Claro. Sobrescrita automática bloqueada; intervenção humana necessária."
                    )[:240]
                    rec.last_error_code = "claro_ticket_conflict"
                    rec.next_attempt_at = None
                    rec.claro_payload_meta = meta
                    rec.save(update_fields=(
                        "operator_ticket_external",
                        "state",
                        "failed_stage",
                        "last_error",
                        "last_error_code",
                        "next_attempt_at",
                        "claro_payload_meta",
                        "updated_at",
                    ))
                    updated_count += 1
                    record_pbroker_event(
                        record=rec,
                        action="EXTERNAL_TICKET_DIVERGENCE",
                        previous_state=previous,
                        new_state=rec.state,
                        actor=actor,
                        actor_label=actor_label,
                        justification=rec.last_error,
                        metadata={
                            "operator_ticket_external": ext_ticket,
                            "otrs_ticket_number": otrs_tn,
                            "error_code": "claro_ticket_conflict",
                        },
                        run=run,
                        audit_result="FAILED",
                        audit_description=f"Divergência na REC {rec.rec_id}: OTRS {otrs_tn} × Claro {ext_ticket}",
                    )
                continue

            # 2. Non-divergent external ticket present on Claro
            if upd["ext_ticket_needs_confirm"]:
                ext_ticket = item["operator_ticket_external"][:80]
                with transaction.atomic():
                    rec = ClaroPBrokerRecord.objects.select_for_update().get(pk=upd["pk"])
                    previous = rec.state
                    meta = _merge_origin_meta(rec.claro_payload_meta, item["claro_payload_meta"])
                    existing_reg = meta.get("registration_confirmation") if isinstance(meta.get("registration_confirmation"), dict) else {}
                    if existing_reg.get("source") != "arion_confirmed":
                        meta["registration_confirmation"] = {
                            "source": "origin_preexisting",
                            "origin_external_ticket": ext_ticket,
                            "ticket_otrs": str(rec.otrs_ticket_number or "").strip(),
                            "confirmed_at_utc": now.isoformat(),
                            "submitted_by_arion": False,
                        }
                    rec.operator_ticket_external = ext_ticket
                    rec.claro_payload_meta = meta
                    if rec.state not in {ClaroPBrokerState.REGISTERED, ClaroPBrokerState.DISCARDED}:
                        rec.state = ClaroPBrokerState.REGISTERED
                        rec.registered_at = rec.registered_at or now
                        rec.failed_stage = ClaroPBrokerRecord.FailedStage.NONE
                        rec.last_error = ""
                        rec.last_error_code = ""
                        rec.next_attempt_at = None
                    rec.save(update_fields=(
                        "operator_ticket_external",
                        "state",
                        "registered_at",
                        "failed_stage",
                        "last_error",
                        "last_error_code",
                        "next_attempt_at",
                        "claro_payload_meta",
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
                        justification=f"Chamado {rec.operator_ticket_external} detectado previamente registrado na origem (Portal Claro).",
                        metadata={
                            "operator_ticket_external": rec.operator_ticket_external,
                            "registration_source": meta["registration_confirmation"]["source"],
                        },
                        run=run,
                        audit_description=f"REC {rec.rec_id} reconciliada com chamado externo {rec.operator_ticket_external}",
                    )
                continue

            # 3. Designation changed on Claro origin -> update snapshot, audit previous value, re-evaluate & re-check OTRS!
            if upd["designation_changed"]:
                rec_snapshot = ClaroPBrokerRecord.objects.get(pk=upd["pk"])
                new_op_desig = item["operator_designation"][:150]
                new_claro_desig = item["claro_designation"][:150] or rec_snapshot.claro_designation
                new_client_raw = item["client_raw"][:150] or rec_snapshot.client_raw
                eligibility = evaluate_designation_eligibility(
                    new_op_desig,
                    claro_designation=new_claro_desig,
                    check_cmdb=True,
                )
                has_real_dispatch_pre = rec_snapshot.email_dispatches.filter(
                    status__in=(
                        ClaroPBrokerEmailDispatch.Status.SENT,
                        ClaroPBrokerEmailDispatch.Status.UNCERTAIN,
                    )
                ).exists()
                otrs_precheck = None
                if (
                    eligibility.eligible
                    and not item["operator_ticket_external"]
                    and not rec_snapshot.has_otrs_ticket
                    and not has_real_dispatch_pre
                ):
                    otrs_precheck = _pre_check_otrs_for_updated_rec(
                        rec_snapshot,
                        new_operator_designation=new_op_desig,
                        cfg=cfg,
                        otrs_client=otrs_client,
                    )

                with transaction.atomic():
                    rec = ClaroPBrokerRecord.objects.select_for_update().get(pk=upd["pk"])
                    previous_state = rec.state
                    previous_designation = str(rec.operator_designation or "").strip()
                    meta = _merge_origin_meta(rec.claro_payload_meta, item["claro_payload_meta"])
                    history = list(meta.get("designation_history") or []) if isinstance(meta.get("designation_history"), list) else []
                    history.append({
                        "previous": previous_designation,
                        "new": new_op_desig,
                        "previous_state": previous_state,
                        "changed_at_utc": now.isoformat(),
                    })
                    meta["designation_history"] = history[-20:]
                    meta["eligibility"] = eligibility.to_meta_dict()

                    rec.operator_designation = new_op_desig
                    rec.claro_designation = new_claro_desig
                    rec.client_raw = new_client_raw
                    if item["interface_status"]:
                        rec.interface_status = item["interface_status"][:40]
                    if item["equipment_status"]:
                        rec.equipment_status = item["equipment_status"][:40]
                    if item["portal_updated_at"]:
                        rec.portal_updated_at = item["portal_updated_at"]

                    resolved = resolve_project_for_client(rec.client_raw)
                    if rec.project_code == ClaroPBrokerProject.DIVERSOS and resolved["project_code"] != ClaroPBrokerProject.DIVERSOS:
                        rec.project_code = resolved["project_code"]
                        rec.canonical_project = resolved["canonical_project"]

                    has_real_dispatch = rec.email_dispatches.filter(
                        status__in=(
                            ClaroPBrokerEmailDispatch.Status.SENT,
                            ClaroPBrokerEmailDispatch.Status.UNCERTAIN,
                        )
                    ).exists()
                    released_simulated_send = False
                    if (
                        not cfg.get("simulation_mode", True)
                        and not rec.is_simulated
                        and not has_real_dispatch
                        and (rec.email_sent_at is not None or rec.email_operation_key)
                    ):
                        rec.email_sent_at = None
                        rec.email_operation_key = None
                        rec.origin_send = ""
                        rec.sent_by_label = ""
                        released_simulated_send = True

                    extra_reason = ""
                    if not eligibility.eligible:
                        rec.state = ClaroPBrokerState.BLOCKED_DESIGNATION
                        rec.last_error = eligibility.reason[:240]
                        rec.last_error_code = "designation_ineligible"
                        rec.next_attempt_at = None
                        extra_reason = eligibility.reason
                    elif has_real_dispatch or rec.has_otrs_ticket:
                        if rec.state == ClaroPBrokerState.BLOCKED_DESIGNATION:
                            rec.state = (
                                ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
                                if rec.has_otrs_ticket
                                else ClaroPBrokerState.AWAITING_OTRS_TICKET
                            )
                            rec.last_error = ""
                            rec.last_error_code = ""
                            rec.next_attempt_at = None
                        extra_reason = "Designação corrigida na origem; envio real anterior preservado sem duplicidade."
                    elif otrs_precheck is not None and otrs_precheck[0] == "unequivocal" and otrs_precheck[1] is not None:
                        _dec, chosen, _cands, diag_reason, since_u, until_u = otrs_precheck
                        meta["otrs_correlation"] = {
                            "status": "unequivocal",
                            "mode": "pre_send",
                            "verified_at_utc": now.isoformat(),
                            "window_since_utc": since_u.isoformat(),
                            "window_until_utc": until_u.isoformat(),
                            "ticket_opened_at_utc": chosen.created_at,
                            "ticket_opened_at_sp": chosen.created_at_sp,
                            "bl_match": chosen.bl_match,
                        }
                        rec.otrs_ticket_number = chosen.ticket_number
                        rec.otrs_ticket_external_id = chosen.ticket_id
                        rec.otrs_queue_name = chosen.queue_name[:200]
                        rec.otrs_ticket_opened_at = chosen.opened_at_utc
                        rec.otrs_candidates = [chosen.to_safe_dict()]
                        rec.otrs_located_at = now
                        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
                        rec.failed_stage = ClaroPBrokerRecord.FailedStage.NONE
                        rec.last_error = ""
                        rec.last_error_code = ""
                        rec.next_attempt_at = None
                        extra_reason = f"Chamado OTRS {chosen.ticket_number} já existente foi localizado e vinculado sem reenviar e-mail."
                    elif otrs_precheck is not None and otrs_precheck[0] in {"ambiguous", "divergent_or_unconfirmed"}:
                        dec, _chosen, cands, diag_reason, since_u, until_u = otrs_precheck
                        meta["otrs_correlation"] = {
                            "status": dec,
                            "mode": "pre_send",
                            "checked_at_utc": now.isoformat(),
                            "window_since_utc": since_u.isoformat(),
                            "window_until_utc": until_u.isoformat(),
                            "candidate_count": len(cands),
                        }
                        rec.otrs_candidates = [c.to_safe_dict() for c in cands[:10]]
                        rec.state = ClaroPBrokerState.NEEDS_INTERVENTION
                        rec.failed_stage = ClaroPBrokerRecord.FailedStage.OTRS
                        rec.last_error = diag_reason[:240]
                        rec.last_error_code = "otrs_multiple_candidates_pre_send" if dec == "ambiguous" else "otrs_unconfirmed_pre_send"
                        rec.next_attempt_at = None
                        extra_reason = diag_reason
                    else:
                        target_state, target_reason = _initial_state_for_new_record(
                            has_external_ticket=False,
                            project_code=rec.project_code,
                            requires_confirmation=resolved["requires_confirmation"] if rec.project_code == resolved["project_code"] else False,
                            operator_designation=rec.operator_designation,
                            claro_designation=rec.claro_designation,
                            eligibility=eligibility,
                            cfg=cfg,
                        )
                        rec.state = target_state
                        rec.failed_stage = ClaroPBrokerRecord.FailedStage.NONE
                        rec.last_error = ""
                        rec.last_error_code = ""
                        rec.next_attempt_at = None
                        extra_reason = target_reason

                    rec.claro_payload_meta = meta
                    rec.save()
                    updated_count += 1
                    record_pbroker_event(
                        record=rec,
                        action="ORIGIN_DESIGNATION_UPDATED",
                        previous_state=previous_state,
                        new_state=rec.state,
                        actor=actor,
                        actor_label=actor_label,
                        justification=(
                            f"Designação alterada na origem Claro de '{previous_designation or 'vazia'}' "
                            f"para '{new_op_desig}'. {extra_reason}"
                        ).strip(),
                        metadata={
                            "previous_operator_designation": previous_designation,
                            "new_operator_designation": new_op_desig,
                            "eligibility_eligible": eligibility.eligible,
                            "eligibility_pattern": eligibility.matched_pattern,
                            "cmdb_status": eligibility.cmdb_status,
                            "released_simulated_send": released_simulated_send,
                        },
                        run=run,
                        audit_description=(
                            f"REC {rec.rec_id}: designação atualizada na origem "
                            f"({previous_designation or 'vazia'} → {new_op_desig})"
                        ),
                    )
                continue

            # 4. Auto-promote eligible AWAITING_CONFIRMATION records in automatic mode (no prior send/ticket)
            if upd["can_auto_promote"]:
                rec_snapshot = ClaroPBrokerRecord.objects.get(pk=upd["pk"])
                eligibility = evaluate_designation_eligibility(
                    rec_snapshot.operator_designation,
                    claro_designation=item["claro_designation"] or rec_snapshot.claro_designation,
                    check_cmdb=True,
                )
                resolved = resolve_project_for_client(rec_snapshot.client_raw)
                target_state, target_reason = _initial_state_for_new_record(
                    has_external_ticket=False,
                    project_code=rec_snapshot.project_code,
                    requires_confirmation=resolved["requires_confirmation"] if rec_snapshot.project_code == resolved["project_code"] else False,
                    operator_designation=rec_snapshot.operator_designation,
                    claro_designation=item["claro_designation"] or rec_snapshot.claro_designation,
                    eligibility=eligibility,
                    cfg=cfg,
                )
                with transaction.atomic():
                    rec = ClaroPBrokerRecord.objects.select_for_update().get(pk=upd["pk"])
                    if (
                        rec.state == ClaroPBrokerState.AWAITING_CONFIRMATION
                        and rec.email_sent_at is None
                        and not rec.has_otrs_ticket
                        and not rec.has_external_ticket
                        and not rec.email_dispatches.filter(
                            status__in=(
                                ClaroPBrokerEmailDispatch.Status.SENT,
                                ClaroPBrokerEmailDispatch.Status.UNCERTAIN,
                            )
                        ).exists()
                    ):
                        meta = _merge_origin_meta(rec.claro_payload_meta, item["claro_payload_meta"])
                        meta["eligibility"] = eligibility.to_meta_dict()
                        rec.claro_payload_meta = meta
                        if item["portal_updated_at"]:
                            rec.portal_updated_at = item["portal_updated_at"]
                        if target_state == ClaroPBrokerState.AWAITING_SEND:
                            previous_state = rec.state
                            rec.state = ClaroPBrokerState.AWAITING_SEND
                            rec.last_error = ""
                            rec.last_error_code = ""
                            rec.next_attempt_at = None
                            rec.save(update_fields=(
                                "state", "last_error", "last_error_code", "next_attempt_at",
                                "portal_updated_at", "claro_payload_meta", "updated_at",
                            ))
                            updated_count += 1
                            record_pbroker_event(
                                record=rec,
                                action="AUTO_RELEASED_FOR_SEND",
                                previous_state=previous_state,
                                new_state=rec.state,
                                actor=actor,
                                actor_label=actor_label,
                                justification=(
                                    "REC elegível em modo automático, sem envio anterior e sem chamado existente; "
                                    f"liberada automaticamente para envio. {target_reason}"
                                ),
                                metadata={
                                    "cmdb_status": eligibility.cmdb_status,
                                    "cmdb_matches_count": eligibility.cmdb_matches_count,
                                    "eligibility_pattern": eligibility.matched_pattern,
                                },
                                run=run,
                                audit_description=f"REC {rec.rec_id} liberada automaticamente para envio",
                            )
                        elif target_state == ClaroPBrokerState.BLOCKED_DESIGNATION:
                            previous_state = rec.state
                            rec.state = ClaroPBrokerState.BLOCKED_DESIGNATION
                            rec.last_error = eligibility.reason[:240]
                            rec.last_error_code = "designation_ineligible"
                            rec.save(update_fields=(
                                "state", "last_error", "last_error_code",
                                "portal_updated_at", "claro_payload_meta", "updated_at",
                            ))
                            updated_count += 1
                            record_pbroker_event(
                                record=rec,
                                action="DESIGNATION_BLOCKED",
                                previous_state=previous_state,
                                new_state=rec.state,
                                actor=actor,
                                actor_label=actor_label,
                                justification=eligibility.reason,
                                run=run,
                            )
                        else:
                            rec.save(update_fields=("portal_updated_at", "claro_payload_meta", "updated_at"))
                            unchanged_count += 1
                    else:
                        unchanged_count += 1
                continue

            # 5. Lightweight origin metadata refresh for non-terminal records
            if upd["meta_needs_refresh"]:
                with transaction.atomic():
                    rec = ClaroPBrokerRecord.objects.select_for_update().get(pk=upd["pk"])
                    if rec.state not in {ClaroPBrokerState.REGISTERED, ClaroPBrokerState.DISCARDED}:
                        meta = _merge_origin_meta(rec.claro_payload_meta, item["claro_payload_meta"])
                        rec.claro_payload_meta = meta
                        if item["claro_designation"]:
                            rec.claro_designation = item["claro_designation"][:150]
                        if item["client_raw"]:
                            rec.client_raw = item["client_raw"][:150]
                        if item["interface_status"]:
                            rec.interface_status = item["interface_status"][:40]
                        if item["equipment_status"]:
                            rec.equipment_status = item["equipment_status"][:40]
                        if item["portal_updated_at"]:
                            rec.portal_updated_at = item["portal_updated_at"]
                        rec.save(update_fields=(
                            "claro_designation",
                            "client_raw",
                            "interface_status",
                            "equipment_status",
                            "portal_updated_at",
                            "claro_payload_meta",
                            "updated_at",
                        ))
                unchanged_count += 1
        except Exception as exc:
            errors.append(f"Falha ao atualizar REC {upd['rec_id']}: {type(exc).__name__}")

    return {
        "found": len(seen_in_batch),
        "created": created_count,
        "updated": updated_count,
        "unchanged": unchanged_count,
        "already_registered": already_registered_count,
        "blocked": blocked_count,
        "errors": errors,
    }
