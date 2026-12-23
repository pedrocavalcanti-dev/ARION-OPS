"""Monitoramento somente-leitura de RECs encerradas no Portal Claro PBroker.

Responsabilidades:
- Sincronizar RECs encerradas (`GET /api/tickets/encerradas`) reutilizando a mesma
  autenticação, credenciais e cliente Claro PBroker já homologado.
- Compartilhar controle de rate limit (reserva de segurança para a automação principal),
  paginação ordenada por `dh_fechamento`, consulta dirigida para chamados ativos no OTRS,
  timeout, retry/backoff, HTTP 429 e lease contra execução concorrente.
- Correlacionar `Claro.chamado_operadora == OTRS.TicketNumber` (exato, completo), validando
  designação e coerência temporal, sem correlacionar apenas pelo BL.
- Gerar alertas internos deduplicados por ciclo de encerramento (`closure_cycle`),
  resolvendo automaticamente quando o analista encerra no OTRS ou quando a Claro confirma
  reabertura.
- Proteger a automação principal contra envios ou registros indevidos em RECs já encerradas.
- NUNCA encerrar chamados no OTRS, NUNCA enviar e-mails por encerramento, NUNCA alterar dados
  na Claro e NUNCA persistir a senha de encerramento.
"""

from __future__ import annotations

from datetime import timedelta
import logging
import re
import time
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from aplicativos.auditoria.services import AuditService
from aplicativos.integracoes.models import (
    IntegrationRun,
    IntegrationSyncState,
    OTRSTicket,
    OTRSTicketConfigItem,
)
from aplicativos.integracoes.services.analytics import BUSINESS_OPEN_STATUSES, TicketQueryService
from aplicativos.integracoes.services.sync_lock import Lease

from ..clients.claro_portal import (
    ClaroPBrokerError,
    ClaroPBrokerRateLimitError,
    DEFAULT_CLOSED_PORTAL_URL,
    TZ_BRASIL,
    parse_portal_datetime,
    strip_closed_rec_secrets,
)
from ..models import (
    ClaroPBrokerClosedAlert,
    ClaroPBrokerClosedAlertRead,
    ClaroPBrokerClosedRecord,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .config_service import (
    build_claro_portal_client,
    effective_claro_pbroker_config,
    get_claro_pbroker_integration,
)
from .normalization import canonical_name_for_project_code, resolve_project_for_client
from .state_machine import record_pbroker_event

logger = logging.getLogger(__name__)

CLOSED_LEASE_KEY = "claro_pbroker_closed"
CLOSED_SYNC_STATE_KEY = "claro_pbroker_closed"
MIN_RATE_LIMIT_RESERVE = 25
PROBE_RATE_LIMIT_RESERVE = 35
TEMPORAL_SKEW_TOLERANCE = timedelta(minutes=10)
MAX_HISTORY_ENTRIES = 30

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")


def _clean_text(value: Any, max_len: int = 240) -> str:
    return " ".join(str(value or "").split()).strip()[:max_len]


def _normalize_designation_token(value: Any) -> str:
    return _NON_ALNUM_RE.sub("", str(value or "").strip().upper())


def _is_truthy_reopened(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    cleaned = str(value).strip().casefold()
    return cleaned in {"1", "true", "sim", "yes", "s", "y"}


def _format_closed_hhmm(dt) -> str:
    if not dt:
        return "horário não informado"
    return timezone.localtime(dt, TZ_BRASIL).strftime("%H:%M")


def _format_closed_full(dt) -> str:
    if not dt:
        return "Não informado"
    return timezone.localtime(dt, TZ_BRASIL).strftime("%d/%m/%Y %H:%M")


def _append_history(record: ClaroPBrokerClosedRecord, event: str, detail: str, *, now=None) -> None:
    entries = list(record.history or []) if isinstance(record.history, list) else []
    entries.append({
        "at": (now or timezone.now()).isoformat(),
        "event": str(event)[:64],
        "detail": _clean_text(detail, 220),
    })
    record.history = entries[-MAX_HISTORY_ENTRIES:]


def _validate_designation_and_time(
    closed_rec: ClaroPBrokerClosedRecord,
    ticket: OTRSTicket,
    linked_designations: list[str],
) -> tuple[bool, str]:
    """Validate designation alignment and temporal coherence between Claro closure and OTRS ticket."""
    # 1. Temporal coherence: Claro cannot have closed the REC well before OTRS ticket opened.
    if closed_rec.portal_closed_at and ticket.source_created_at:
        if closed_rec.portal_closed_at < (ticket.source_created_at - TEMPORAL_SKEW_TOLERANCE):
            return (
                False,
                "Incoerência temporal: encerramento na Claro é anterior à abertura do chamado OTRS.",
            )

    # 2. Designation consistency check (when both sides provide designations).
    claro_tokens = {
        tok
        for tok in (
            _normalize_designation_token(closed_rec.operator_designation),
            _normalize_designation_token(closed_rec.claro_designation),
            _normalize_designation_token(closed_rec.acesso_lp_claro),
        )
        if len(tok) >= 4
    }
    if not claro_tokens:
        return True, ""

    title_norm = _normalize_designation_token(ticket.title)
    if any(tok in title_norm for tok in claro_tokens):
        return True, ""

    otrs_tokens = {
        _normalize_designation_token(desig)
        for desig in linked_designations
        if len(_normalize_designation_token(desig)) >= 4
    }
    if not otrs_tokens:
        # Ticket has no linked CMDB designations yet — exact TicketNumber match remains valid.
        return True, ""

    if claro_tokens & otrs_tokens:
        return True, ""
    if any(ct in ot or ot in ct for ct in claro_tokens for ot in otrs_tokens):
        return True, ""

    return (
        False,
        f"Divergência de designação: Claro ({closed_rec.operator_designation or closed_rec.claro_designation}) "
        f"difere do(s) link(s) vinculado(s) no OTRS ({', '.join(linked_designations[:2])}).",
    )


def _upsert_closed_record(raw_item: dict[str, Any], *, now) -> tuple[ClaroPBrokerClosedRecord | None, str]:
    """Upsert a single sanitized closed REC from Claro API without storing any closing password."""
    safe = strip_closed_rec_secrets(raw_item)
    rec_id = _clean_text(safe.get("num_recup"), 64)
    if not rec_id:
        return None, "skipped"

    ticket_num = _clean_text(safe.get("chamado_operadora"), 80)
    client_raw = _clean_text(safe.get("cliente"), 200)
    operator_name = _clean_text(safe.get("operadora"), 120)
    claro_desig = _clean_text(safe.get("designacao"), 160)
    op_desig = _clean_text(safe.get("designacao_operadora"), 160)
    acesso_lp = _clean_text(safe.get("acesso_lp_claro"), 120)
    portal_status = (_clean_text(safe.get("status"), 16) or "F").upper()
    reaberto = _is_truthy_reopened(safe.get("ticket_reaberto"))
    opened_at = parse_portal_datetime(safe.get("data_abertura"))
    closed_at = parse_portal_datetime(safe.get("dh_fechamento"))
    fato = _clean_text(safe.get("fato"), 240)
    causa = _clean_text(safe.get("causa"), 240)
    acao = _clean_text(safe.get("acao"), 240)

    resolved_proj = resolve_project_for_client(client_raw)
    project_code = resolved_proj["project_code"]
    canonical_project = resolved_proj.get("canonical_project") or canonical_name_for_project_code(project_code)

    with transaction.atomic():
        existing = ClaroPBrokerClosedRecord.objects.select_for_update().filter(rec_id=rec_id).first()
        if existing is None:
            rec = ClaroPBrokerClosedRecord.objects.create(
                rec_id=rec_id,
                operator_ticket_number=ticket_num,
                client_raw=client_raw,
                operator_name=operator_name,
                project_code=project_code,
                canonical_project=canonical_project,
                claro_designation=claro_desig,
                operator_designation=op_desig,
                acesso_lp_claro=acesso_lp,
                portal_status=portal_status,
                ticket_reaberto=reaberto,
                portal_opened_at=opened_at,
                portal_closed_at=closed_at,
                fato=fato,
                causa=causa,
                acao=acao,
                first_detected_at=now,
                last_synced_at=now,
                history=[{
                    "at": now.isoformat(),
                    "event": "CLOSED_DETECTED",
                    "detail": f"Status={portal_status} chamado={ticket_num or '—'} fechamento={_format_closed_full(closed_at)}",
                }],
            )
            return rec, "created"

        changes: list[str] = []
        was_reopened = (
            existing.correlation_status == ClaroPBrokerClosedRecord.CorrelationStatus.REOPENED_IN_CLARO
            or not existing.is_confirmed_closed_in_claro
        )
        now_confirmed_closed = portal_status == "F" and not reaberto

        field_updates = {
            "operator_ticket_number": ticket_num,
            "client_raw": client_raw,
            "operator_name": operator_name,
            "project_code": project_code,
            "canonical_project": canonical_project,
            "claro_designation": claro_desig,
            "operator_designation": op_desig,
            "acesso_lp_claro": acesso_lp,
            "portal_status": portal_status,
            "ticket_reaberto": reaberto,
            "portal_opened_at": opened_at,
            "portal_closed_at": closed_at,
            "fato": fato,
            "causa": causa,
            "acao": acao,
        }
        changed_fields: list[str] = ["last_synced_at", "updated_at"]
        for fname, new_val in field_updates.items():
            old_val = getattr(existing, fname)
            if old_val != new_val:
                setattr(existing, fname, new_val)
                changed_fields.append(fname)
                if fname in {"operator_ticket_number", "portal_status", "ticket_reaberto", "portal_closed_at", "causa", "operator_designation"}:
                    changes.append(f"{fname}: {old_val or '—'} -> {new_val or '—'}")

        if was_reopened and now_confirmed_closed:
            existing.closure_cycle = int(existing.closure_cycle or 1) + 1
            existing.reopened_confirmed_at = None
            existing.resolved_at = None
            changed_fields.extend(["closure_cycle", "reopened_confirmed_at", "resolved_at"])
            _append_history(
                existing,
                "RECLOSED_AFTER_REOPEN",
                f"Novo encerramento confirmado na Claro (ciclo {existing.closure_cycle}) em {_format_closed_full(closed_at)}.",
                now=now,
            )
            changed_fields.append("history")
        elif changes:
            _append_history(existing, "ORIGIN_UPDATED", "; ".join(changes[:4]), now=now)
            changed_fields.append("history")

        existing.last_synced_at = now
        existing.save(update_fields=tuple(dict.fromkeys(changed_fields)))
        return existing, ("updated" if changes or (was_reopened and now_confirmed_closed) else "unchanged")


def mark_closed_record_reopened(
    closed_rec: ClaroPBrokerClosedRecord,
    *,
    reason: str,
    portal_status: str = "A",
    now=None,
) -> bool:
    """Confirm origin reopening of a previously closed REC and update active alerts."""
    current = now or timezone.now()
    with transaction.atomic():
        locked = ClaroPBrokerClosedRecord.objects.select_for_update().get(pk=closed_rec.pk)
        if locked.correlation_status == ClaroPBrokerClosedRecord.CorrelationStatus.REOPENED_IN_CLARO:
            return False
        locked.portal_status = (str(portal_status or "A").strip().upper() or "A")[:16]
        locked.ticket_reaberto = True
        locked.correlation_status = ClaroPBrokerClosedRecord.CorrelationStatus.REOPENED_IN_CLARO
        locked.correlation_note = _clean_text(reason, 240)
        locked.reopened_confirmed_at = current
        locked.resolved_at = current
        locked.last_synced_at = current
        _append_history(locked, "REOPENED_CONFIRMED", reason, now=current)
        locked.save(update_fields=(
            "portal_status",
            "ticket_reaberto",
            "correlation_status",
            "correlation_note",
            "reopened_confirmed_at",
            "resolved_at",
            "last_synced_at",
            "history",
            "updated_at",
        ))
        ClaroPBrokerClosedAlert.objects.filter(
            closed_record=locked,
            status=ClaroPBrokerClosedAlert.Status.ACTIVE,
        ).update(
            status=ClaroPBrokerClosedAlert.Status.RESOLVED_CLARO_REOPENED,
            resolved_at=current,
            updated_at=current,
        )
    return True


def reconcile_closed_records_with_otrs(*, rec_ids: list[str] | None = None, now=None) -> dict[str, int]:
    """Correlate local ClaroPBrokerClosedRecord mirror against local OTRSTicket mirror.

    Safe, read-only toward OTRS/Claro (local DB only). Called after closed sync AND
    after OTRS FAST/FULL sync so closed tickets leave the alert tab immediately.
    """
    current = now or timezone.now()
    qs = ClaroPBrokerClosedRecord.objects.all()
    if rec_ids is not None:
        qs = qs.filter(rec_id__in=rec_ids)
    else:
        # Reconcile all records that either have an operator ticket or are pending/review/reopened.
        qs = qs.filter(
            Q(correlation_status__in=(
                ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS,
                ClaroPBrokerClosedRecord.CorrelationStatus.NEEDS_REVIEW,
                ClaroPBrokerClosedRecord.CorrelationStatus.NO_OTRS_TICKET,
            ))
            | ~Q(operator_ticket_number="")
        )

    records = list(qs)
    if not records:
        return {"checked": 0, "open_in_otrs": 0, "resolved": 0, "needs_review": 0, "alerts_created": 0}

    ticket_numbers = sorted({r.operator_ticket_number.strip() for r in records if r.operator_ticket_number.strip()})
    otrs_by_number: dict[str, OTRSTicket] = {}
    if ticket_numbers:
        for t in OTRSTicket.objects.filter(ticket_number__in=ticket_numbers):
            otrs_by_number[t.ticket_number.strip()] = t

    ticket_pks = [t.pk for t in otrs_by_number.values()]
    desigs_by_ticket_pk: dict[int, list[str]] = {}
    if ticket_pks:
        for rel in (
            OTRSTicketConfigItem.objects.filter(ticket_id__in=ticket_pks, is_present_in_source=True)
            .select_related("cmdb_link")
        ):
            if rel.cmdb_link and (rel.cmdb_link.designation or rel.cmdb_link.name):
                desigs_by_ticket_pk.setdefault(rel.ticket_id, []).append(
                    rel.cmdb_link.designation or rel.cmdb_link.name
                )

    stats = {"checked": 0, "open_in_otrs": 0, "resolved": 0, "needs_review": 0, "alerts_created": 0}
    for rec in records:
        stats["checked"] += 1
        with transaction.atomic():
            locked = ClaroPBrokerClosedRecord.objects.select_for_update().get(pk=rec.pk)
            if not locked.is_confirmed_closed_in_claro:
                if locked.correlation_status != ClaroPBrokerClosedRecord.CorrelationStatus.REOPENED_IN_CLARO:
                    locked.correlation_status = ClaroPBrokerClosedRecord.CorrelationStatus.REOPENED_IN_CLARO
                    locked.reopened_confirmed_at = locked.reopened_confirmed_at or current
                    locked.resolved_at = locked.resolved_at or current
                    locked.save(update_fields=("correlation_status", "reopened_confirmed_at", "resolved_at", "updated_at"))
                ClaroPBrokerClosedAlert.objects.filter(
                    closed_record=locked,
                    status=ClaroPBrokerClosedAlert.Status.ACTIVE,
                ).update(
                    status=ClaroPBrokerClosedAlert.Status.RESOLVED_CLARO_REOPENED,
                    resolved_at=current,
                    updated_at=current,
                )
                continue

            tnum = locked.operator_ticket_number.strip()
            ticket = otrs_by_number.get(tnum) if tnum else None
            if ticket is None:
                prev = locked.correlation_status
                if prev != ClaroPBrokerClosedRecord.CorrelationStatus.NO_OTRS_TICKET:
                    locked.correlation_status = ClaroPBrokerClosedRecord.CorrelationStatus.NO_OTRS_TICKET
                    locked.otrs_ticket_external_id = None
                    locked.otrs_ticket_number = ""
                    locked.otrs_queue_name = ""
                    locked.otrs_business_status = ""
                    locked.correlation_note = (
                        "Sem chamado OTRS informado na Claro." if not tnum
                        else f"Chamado {tnum} não encontrado no espelho local OTRS."
                    )
                    locked.save(update_fields=(
                        "correlation_status", "otrs_ticket_external_id", "otrs_ticket_number",
                        "otrs_queue_name", "otrs_business_status", "correlation_note", "updated_at",
                    ))
                continue

            linked_desigs = desigs_by_ticket_pk.get(ticket.pk, [])
            valid, note = _validate_designation_and_time(locked, ticket, linked_desigs)
            is_otrs_active = (
                ticket.business_status in BUSINESS_OPEN_STATUSES
                and ticket.is_present_in_queue
                and ticket.queue_name in TicketQueryService.QUEUE_NAMES
            )

            if not valid:
                prev = locked.correlation_status
                locked.correlation_status = ClaroPBrokerClosedRecord.CorrelationStatus.NEEDS_REVIEW
                locked.otrs_ticket_external_id = ticket.external_id
                locked.otrs_ticket_number = ticket.ticket_number
                locked.otrs_queue_name = ticket.queue_name[:200]
                locked.otrs_business_status = ticket.business_status[:24]
                locked.correlation_note = note[:240]
                if prev != locked.correlation_status:
                    _append_history(locked, "CORRELATION_NEEDS_REVIEW", note, now=current)
                locked.save(update_fields=(
                    "correlation_status", "otrs_ticket_external_id", "otrs_ticket_number",
                    "otrs_queue_name", "otrs_business_status", "correlation_note", "history", "updated_at",
                ))
                stats["needs_review"] += 1
                continue

            if is_otrs_active:
                prev = locked.correlation_status
                locked.correlation_status = ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS
                locked.otrs_ticket_external_id = ticket.external_id
                locked.otrs_ticket_number = ticket.ticket_number
                locked.otrs_queue_name = ticket.queue_name[:200]
                locked.otrs_business_status = ticket.business_status[:24]
                locked.correlation_note = ""
                if not locked.pending_since or prev != ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS:
                    locked.pending_since = locked.portal_closed_at or current
                locked.resolved_at = None
                if prev != ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS:
                    _append_history(
                        locked,
                        "PENDING_OTRS_CLOSURE",
                        f"REC encerrada na Claro com chamado OTRS {ticket.ticket_number} ainda ativo ({ticket.business_status}).",
                        now=current,
                    )
                locked.save(update_fields=(
                    "correlation_status", "otrs_ticket_external_id", "otrs_ticket_number",
                    "otrs_queue_name", "otrs_business_status", "correlation_note",
                    "pending_since", "resolved_at", "history", "updated_at",
                ))
                stats["open_in_otrs"] += 1

                alert_title = "Chamado encerrado na Claro"
                alert_msg = (
                    f"A REC {locked.rec_id} foi encerrada às {_format_closed_hhmm(locked.portal_closed_at)}. "
                    f"O chamado OTRS {ticket.ticket_number} ainda está ativo. Valide o encerramento."
                )
                alert, created = ClaroPBrokerClosedAlert.objects.get_or_create(
                    closed_record=locked,
                    closure_cycle=locked.closure_cycle,
                    defaults={
                        "otrs_ticket_external_id": ticket.external_id,
                        "otrs_ticket_number": ticket.ticket_number,
                        "title": alert_title,
                        "message": alert_msg[:400],
                        "status": ClaroPBrokerClosedAlert.Status.ACTIVE,
                        "created_at": current,
                    },
                )
                if created:
                    stats["alerts_created"] += 1
                    AuditService.record(
                        user=None,
                        category="INTEGRATION",
                        action="CLARO_CLOSED_OTRS_OPEN_DETECTED",
                        module="Chamados",
                        description=alert_msg[:240],
                        obj=locked,
                        metadata={
                            "rec_id": locked.rec_id,
                            "otrs_ticket_number": ticket.ticket_number,
                            "otrs_ticket_external_id": ticket.external_id,
                            "closure_cycle": locked.closure_cycle,
                        },
                    )
                elif alert.status != ClaroPBrokerClosedAlert.Status.ACTIVE:
                    alert.status = ClaroPBrokerClosedAlert.Status.ACTIVE
                    alert.resolved_at = None
                    alert.message = alert_msg[:400]
                    alert.save(update_fields=("status", "resolved_at", "message", "updated_at"))
            else:
                prev = locked.correlation_status
                locked.correlation_status = ClaroPBrokerClosedRecord.CorrelationStatus.CLOSED_IN_OTRS
                locked.otrs_ticket_external_id = ticket.external_id
                locked.otrs_ticket_number = ticket.ticket_number
                locked.otrs_queue_name = ticket.queue_name[:200]
                locked.otrs_business_status = ticket.business_status[:24]
                locked.correlation_note = ""
                if prev == ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS:
                    locked.resolved_at = current
                    _append_history(
                        locked,
                        "RESOLVED_OTRS_CLOSED",
                        f"Chamado OTRS {ticket.ticket_number} encerrado ({ticket.business_status}); pendência resolvida automaticamente.",
                        now=current,
                    )
                    stats["resolved"] += 1
                locked.save(update_fields=(
                    "correlation_status", "otrs_ticket_external_id", "otrs_ticket_number",
                    "otrs_queue_name", "otrs_business_status", "correlation_note",
                    "resolved_at", "history", "updated_at",
                ))
                ClaroPBrokerClosedAlert.objects.filter(
                    closed_record=locked,
                    status=ClaroPBrokerClosedAlert.Status.ACTIVE,
                ).update(
                    status=ClaroPBrokerClosedAlert.Status.RESOLVED_OTRS_CLOSED,
                    resolved_at=current,
                    updated_at=current,
                )

    return stats


def reconcile_active_pbroker_records_with_closed(*, rec_ids: list[str] | None = None, now=None) -> int:
    """Protect main automation: if an active ClaroPBrokerRecord is confirmed closed on Claro,
    reconcile it and permanently block new automatic emails or registrations for that REC.
    """
    current = now or timezone.now()
    closed_qs = ClaroPBrokerClosedRecord.objects.filter(portal_status="F", ticket_reaberto=False)
    if rec_ids is not None:
        closed_qs = closed_qs.filter(rec_id__in=rec_ids)
    closed_map = {c.rec_id: c for c in closed_qs}
    if not closed_map:
        return 0

    non_terminal_states = (
        ClaroPBrokerState.COLLECTED,
        ClaroPBrokerState.AWAITING_SEND,
        ClaroPBrokerState.AWAITING_CONFIRMATION,
        ClaroPBrokerState.EMAIL_SENT,
        ClaroPBrokerState.AWAITING_OTRS_TICKET,
        ClaroPBrokerState.TICKET_LOCATED,
        ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
        ClaroPBrokerState.RECOVERABLE_FAILURE,
        ClaroPBrokerState.NEEDS_INTERVENTION,
    )
    active_recs = list(
        ClaroPBrokerRecord.objects.filter(
            rec_id__in=list(closed_map.keys()),
            state__in=non_terminal_states,
            is_historical_import=False,
        )
    )
    reconciled = 0
    for rec in active_recs:
        closed_info = closed_map.get(rec.rec_id)
        if not closed_info:
            continue
        with transaction.atomic():
            locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=rec.pk)
            if locked.state not in non_terminal_states:
                continue
            prev_state = locked.state
            ext_ticket = closed_info.operator_ticket_number.strip()
            meta = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}
            meta["origin_closure"] = {
                "status": closed_info.portal_status,
                "closed_at_utc": closed_info.portal_closed_at.isoformat() if closed_info.portal_closed_at else "",
                "operator_ticket_external": ext_ticket,
                "causa": closed_info.causa,
                "reconciled_at_utc": current.isoformat(),
            }
            if ext_ticket:
                locked.operator_ticket_external = ext_ticket[:80]
                locked.state = ClaroPBrokerState.REGISTERED
                locked.registered_at = locked.registered_at or closed_info.portal_closed_at or current
            else:
                locked.state = ClaroPBrokerState.DISCARDED
                locked.discard_reason = (
                    f"REC encerrada na origem (Portal Claro) em {_format_closed_full(closed_info.portal_closed_at)} "
                    "antes da conclusão do fluxo automático; novos disparos bloqueados."
                )[:240]
            locked.next_attempt_at = None
            locked.last_error = ""
            locked.last_error_code = "origin_closed_in_claro"
            locked.claro_payload_meta = meta
            locked.save(update_fields=(
                "operator_ticket_external",
                "state",
                "registered_at",
                "discard_reason",
                "next_attempt_at",
                "last_error",
                "last_error_code",
                "claro_payload_meta",
                "updated_at",
            ))
            record_pbroker_event(
                record=locked,
                action="ORIGIN_CLOSED_RECONCILED",
                previous_state=prev_state,
                new_state=locked.state,
                justification=(
                    f"REC {locked.rec_id} detectada como encerrada (status F) no Portal Claro em "
                    f"{_format_closed_full(closed_info.portal_closed_at)}. Fluxo automático encerrado para evitar "
                    "disparo de e-mail ou registro indevido."
                ),
                metadata={
                    "closed_at_utc": closed_info.portal_closed_at.isoformat() if closed_info.portal_closed_at else "",
                    "operator_ticket_external": ext_ticket,
                    "causa": closed_info.causa,
                },
                audit_description=f"REC {locked.rec_id} reconciliada como encerrada na Claro (fluxo automático bloqueado)",
            )
            reconciled += 1
    return reconciled


def is_rec_confirmed_closed_in_mirror(rec_id: str) -> ClaroPBrokerClosedRecord | None:
    """Quick local check used by email/registration guards to block writes on closed RECs."""
    key = str(rec_id or "").strip()
    if not key:
        return None
    return ClaroPBrokerClosedRecord.objects.filter(
        rec_id=key,
        portal_status="F",
        ticket_reaberto=False,
    ).first()


def _check_reopenings(client, *, now) -> int:
    """Confirm reopening ONLY via explicit origin response (never from missing page or API error)."""
    pending_recs = list(
        ClaroPBrokerClosedRecord.objects.filter(
            correlation_status=ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS,
            portal_status="F",
            ticket_reaberto=False,
        ).order_by("last_synced_at")[:15]
    )
    if not pending_recs:
        return 0
    reopened_count = 0
    for rec in pending_recs:
        rl = client.rate_limit_snapshot()
        if rl.get("remaining") is not None and int(rl["remaining"]) <= PROBE_RATE_LIMIT_RESERVE:
            break
        try:
            detail = client.get_rec_detail(rec.rec_id)
        except ClaroPBrokerError:
            # Temporary error is NEVER evidence of reopening.
            continue
        if not isinstance(detail, dict) or not detail:
            continue
        origin_status = str(detail.get("status") or "").strip().upper()
        origin_reaberto = _is_truthy_reopened(detail.get("ticket_reaberto"))
        if (origin_status and origin_status != "F") or origin_reaberto:
            if mark_closed_record_reopened(
                rec,
                reason=f"Reabertura confirmada pela origem Claro (status={origin_status or 'A'}, ticket_reaberto={origin_reaberto}).",
                portal_status=origin_status or "A",
                now=now,
            ):
                reopened_count += 1
    return reopened_count


def _store_rate_limit_snapshot(integration, rate_limit: dict[str, Any]) -> None:
    if not rate_limit or (rate_limit.get("limit") is None and rate_limit.get("remaining") is None):
        return
    cfg = dict(integration.config or {}) if isinstance(integration.config, dict) else {}
    cfg["last_rate_limit"] = {
        "limit": rate_limit.get("limit"),
        "remaining": rate_limit.get("remaining"),
        "retry_after_seconds": rate_limit.get("retry_after_seconds"),
        "observed_at_utc": timezone.now().isoformat(),
    }
    integration.config = cfg
    integration.save(update_fields=("config", "updated_at"))


def sync_closed_recs(
    *,
    portal_client=None,
    force: bool = False,
    requested_by=None,
    job_request=None,
    pages_override: int | None = None,
    probe_active_otrs: bool = True,
) -> dict[str, Any]:
    """Execute one lease-protected read-only sync of closed Claro RECs and OTRS correlation."""
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    now = timezone.now()

    if not force and (not integration.enabled or not cfg["closed_monitor_enabled"]):
        return {"skipped": True, "reason": "monitor_disabled"}

    lease = Lease(CLOSED_LEASE_KEY)
    if not lease.acquire():
        return {"skipped": True, "reason": "lease_busy"}

    stop_hb, hb_thread = lease.keep_alive()
    sync_state, _ = IntegrationSyncState.objects.get_or_create(key=CLOSED_SYNC_STATE_KEY)
    sync_state.last_started_at = now
    sync_state.save(update_fields=("last_started_at", "updated_at"))

    run = IntegrationRun.objects.create(
        integration=integration,
        operation=IntegrationRun.Operation.CLARO_CLOSED,
        status=IntegrationRun.Status.RUNNING,
        triggered_by=requested_by if getattr(requested_by, "is_authenticated", False) else None,
    )
    if job_request is not None:
        job_request.status = job_request.Status.RUNNING
        job_request.started_at = now
        job_request.run = run
        job_request.save(update_fields=("status", "started_at", "run"))

    started_perf = time.perf_counter()
    summary: dict[str, Any] = {
        "total_remote": 0,
        "pages_fetched": 0,
        "rows_processed": 0,
        "created": 0,
        "updated": 0,
        "unchanged": 0,
        "probed_active_tickets": 0,
        "probed_hits": 0,
        "reopened_confirmed": 0,
        "open_in_otrs": 0,
        "resolved": 0,
        "needs_review": 0,
        "alerts_created": 0,
        "active_pbroker_reconciled": 0,
        "rate_limited": False,
        "rate_limit": {},
    }

    touched_rec_ids: set[str] = set()
    try:
        own_client = portal_client is None
        client = build_claro_portal_client(integration, client_override=portal_client)
        try:
            if own_client:
                client.__enter__()

            max_pages = max(1, min(int(pages_override or cfg["closed_monitor_pages_per_cycle"]), 10))
            per_page = 100

            # 1. Paginated sweep ordered by dh_fechamento DESC (captures old RECs closed recently!)
            for page_num in range(1, max_pages + 1):
                rl = client.rate_limit_snapshot()
                if rl.get("remaining") is not None and int(rl["remaining"]) <= MIN_RATE_LIMIT_RESERVE:
                    summary["rate_limited"] = True
                    break
                page_data = client.list_closed_recs(
                    page=page_num,
                    per_page=per_page,
                    sort_by="dh_fechamento",
                    sort_desc=1,
                )
                summary["pages_fetched"] += 1
                summary["total_remote"] = int(page_data.get("total") or 0)
                summary["rate_limit"] = page_data.get("rate_limit") or client.rate_limit_snapshot()
                rows = page_data.get("rows") or []
                for row in rows:
                    rec_obj, status_tag = _upsert_closed_record(row, now=now)
                    if rec_obj is not None:
                        touched_rec_ids.add(rec_obj.rec_id)
                        summary["rows_processed"] += 1
                        if status_tag in {"created", "updated", "unchanged"}:
                            summary[status_tag] += 1
                run.progress_total = min(summary["total_remote"], max_pages * per_page) if summary["total_remote"] else summary["rows_processed"]
                run.records_processed = summary["rows_processed"]
                run.save(update_fields=("progress_total", "records_processed"))
                if len(rows) < per_page or (page_num * per_page) >= summary["total_remote"]:
                    break

            # 2. Targeted lookup for currently active OTRS tickets (captures manual & older tickets!)
            probe_limit = int(cfg.get("closed_monitor_active_probe_limit", 25))
            if probe_active_otrs and probe_limit > 0 and not summary["rate_limited"]:
                active_ticket_numbers = list(
                    OTRSTicket.objects.filter(
                        business_status__in=BUSINESS_OPEN_STATUSES,
                        is_present_in_queue=True,
                        queue_name__in=TicketQueryService.QUEUE_NAMES,
                    )
                    .exclude(ticket_number="")
                    .order_by("-source_changed_at", "-pk")
                    .values_list("ticket_number", flat=True)[:probe_limit * 2]
                )
                already_known_open = set(
                    ClaroPBrokerClosedRecord.objects.filter(
                        operator_ticket_number__in=active_ticket_numbers,
                        portal_status="F",
                        ticket_reaberto=False,
                    ).values_list("operator_ticket_number", flat=True)
                )
                candidates_to_probe = [tn for tn in active_ticket_numbers if tn not in already_known_open][:probe_limit]
                for tnum in candidates_to_probe:
                    rl = client.rate_limit_snapshot()
                    if rl.get("remaining") is not None and int(rl["remaining"]) <= PROBE_RATE_LIMIT_RESERVE:
                        summary["rate_limited"] = True
                        break
                    try:
                        probe_data = client.list_closed_recs(
                            page=1,
                            per_page=5,
                            sort_by="dh_fechamento",
                            sort_desc=1,
                            chamado_operadora=tnum,
                        )
                    except ClaroPBrokerRateLimitError:
                        summary["rate_limited"] = True
                        break
                    summary["probed_active_tickets"] += 1
                    summary["rate_limit"] = probe_data.get("rate_limit") or client.rate_limit_snapshot()
                    for row in probe_data.get("rows") or []:
                        rec_obj, status_tag = _upsert_closed_record(row, now=now)
                        if rec_obj is not None:
                            touched_rec_ids.add(rec_obj.rec_id)
                            summary["probed_hits"] += 1
                            summary["rows_processed"] += 1
                            if status_tag in {"created", "updated", "unchanged"}:
                                summary[status_tag] += 1

            # 3. Confirm possible reopenings on currently active OPEN_IN_OTRS records
            if not summary["rate_limited"]:
                summary["reopened_confirmed"] = _check_reopenings(client, now=now)

            summary["rate_limit"] = client.rate_limit_snapshot()
            _store_rate_limit_snapshot(integration, summary["rate_limit"])
        finally:
            if own_client:
                client.close()

        # 4. Correlate closed mirror with OTRS mirror & protect main automation
        corr = reconcile_closed_records_with_otrs(now=now)
        summary["open_in_otrs"] = corr["open_in_otrs"]
        summary["resolved"] = corr["resolved"]
        summary["needs_review"] = corr["needs_review"]
        summary["alerts_created"] = corr["alerts_created"]
        summary["active_pbroker_reconciled"] = reconcile_active_pbroker_records_with_closed(
            rec_ids=list(touched_rec_ids) if touched_rec_ids else None,
            now=now,
        )

        elapsed_ms = max(0, int((time.perf_counter() - started_perf) * 1000))
        finished_at = timezone.now()
        total_mirror = ClaroPBrokerClosedRecord.objects.count()
        pending_total = ClaroPBrokerClosedRecord.objects.filter(
            correlation_status=ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS,
        ).count()

        run.status = (
            IntegrationRun.Status.PARTIAL if summary["rate_limited"] else IntegrationRun.Status.SUCCESS
        )
        run.finished_at = finished_at
        run.duration_ms = elapsed_ms
        run.records_found = summary["total_remote"]
        run.records_processed = summary["rows_processed"]
        run.records_created = summary["created"]
        run.records_updated = summary["updated"]
        run.records_unchanged = summary["unchanged"]
        run.message = (
            f"Encerradas sincronizadas: {summary['rows_processed']} (espelho={total_mirror}); "
            f"OTRS abertos={pending_total}; novos alertas={summary['alerts_created']}; "
            f"reabertas={summary['reopened_confirmed']}."
        )[:240]
        run.save()

        sync_state.last_success_at = finished_at
        sync_state.last_error = ""
        sync_state.last_error_at = None
        sync_state.failure_count = 0
        sync_state.last_duration_ms = elapsed_ms
        sync_state.records_count = total_mirror
        sync_state.save(update_fields=(
            "last_success_at",
            "last_error",
            "last_error_at",
            "failure_count",
            "last_duration_ms",
            "records_count",
            "updated_at",
        ))
        if job_request is not None:
            job_request.status = job_request.Status.COMPLETED
            job_request.result_summary = summary
            job_request.finished_at = finished_at
            job_request.save(update_fields=("status", "result_summary", "finished_at"))
        return summary

    except ClaroPBrokerError as exc:
        elapsed_ms = max(0, int((time.perf_counter() - started_perf) * 1000))
        finished_at = timezone.now()
        safe_err = exc.safe_message[:240]
        run.status = IntegrationRun.Status.FAILED
        run.finished_at = finished_at
        run.duration_ms = elapsed_ms
        run.message = safe_err
        run.save()
        sync_state.last_error_at = finished_at
        sync_state.last_error = safe_err
        sync_state.failure_count = min(int(sync_state.failure_count or 0) + 1, 10)
        sync_state.last_duration_ms = elapsed_ms
        sync_state.save(update_fields=(
            "last_error_at", "last_error", "failure_count", "last_duration_ms", "updated_at",
        ))
        if job_request is not None:
            job_request.status = job_request.Status.FAILED
            job_request.error_message = safe_err
            job_request.finished_at = finished_at
            job_request.save(update_fields=("status", "error_message", "finished_at"))
        return {"failed": True, "error": safe_err, "rate_limited": isinstance(exc, ClaroPBrokerRateLimitError)}
    except Exception as exc:
        elapsed_ms = max(0, int((time.perf_counter() - started_perf) * 1000))
        finished_at = timezone.now()
        safe_err = f"Falha inesperada na sincronização de RECs encerradas ({type(exc).__name__})."
        logger.exception("Claro PBroker closed monitor sync failed unexpectedly.")
        run.status = IntegrationRun.Status.FAILED
        run.finished_at = finished_at
        run.duration_ms = elapsed_ms
        run.message = safe_err
        run.save()
        sync_state.last_error_at = finished_at
        sync_state.last_error = safe_err
        sync_state.failure_count = min(int(sync_state.failure_count or 0) + 1, 10)
        sync_state.last_duration_ms = elapsed_ms
        sync_state.save(update_fields=(
            "last_error_at", "last_error", "failure_count", "last_duration_ms", "updated_at",
        ))
        if job_request is not None:
            job_request.status = job_request.Status.FAILED
            job_request.error_message = safe_err
            job_request.finished_at = finished_at
            job_request.save(update_fields=("status", "error_message", "finished_at"))
        return {"failed": True, "error": safe_err}
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2)
        lease.release()


def closed_monitor_tick(*, now=None) -> dict[str, Any] | None:
    """Worker scheduler tick for closed RECs monitoring (respecting interval & exponential backoff)."""
    current = now or timezone.now()
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    if not integration.enabled or not cfg["closed_monitor_enabled"]:
        return None

    sync_state, _ = IntegrationSyncState.objects.get_or_create(key=CLOSED_SYNC_STATE_KEY)
    interval = timedelta(seconds=cfg["closed_monitor_interval_seconds"])

    if sync_state.last_error_at and (
        sync_state.last_success_at is None or sync_state.last_error_at > sync_state.last_success_at
    ):
        backoff_min = min(30, 2 ** min(max(int(sync_state.failure_count or 1), 1), 5))
        if current < sync_state.last_error_at + timedelta(minutes=backoff_min):
            return None
    elif sync_state.last_success_at and current < sync_state.last_success_at + interval:
        return None

    return sync_closed_recs(force=False)


def active_closed_map_for_ticket_ids(ticket_external_ids: list[int] | set[int]) -> dict[int, ClaroPBrokerClosedRecord]:
    """Return {otrs_ticket_external_id: ClaroPBrokerClosedRecord} for confirmed closed RECs with open OTRS."""
    ids = [int(i) for i in ticket_external_ids if i]
    if not ids:
        return {}
    rows = (
        ClaroPBrokerClosedRecord.objects.filter(
            otrs_ticket_external_id__in=ids,
            correlation_status=ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS,
            portal_status="F",
            ticket_reaberto=False,
        )
        .order_by("-portal_closed_at", "-last_synced_at")
    )
    mapping: dict[int, ClaroPBrokerClosedRecord] = {}
    for row in rows:
        if row.otrs_ticket_external_id and row.otrs_ticket_external_id not in mapping:
            mapping[row.otrs_ticket_external_id] = row
    return mapping


def unread_closed_alerts_for_user(user, scoped_ticket_external_ids) -> list[ClaroPBrokerClosedAlert]:
    """Return active alerts within the user's scoped active tickets that the user has not yet read."""
    if not getattr(user, "is_authenticated", False):
        return []
    read_ids = ClaroPBrokerClosedAlertRead.objects.filter(user=user).values("alert_id")
    return list(
        ClaroPBrokerClosedAlert.objects.filter(
            status=ClaroPBrokerClosedAlert.Status.ACTIVE,
            otrs_ticket_external_id__in=scoped_ticket_external_ids,
        )
        .exclude(pk__in=read_ids)
        .select_related("closed_record")
        .order_by("-created_at")[:10]
    )


def closed_monitor_summary(user=None) -> dict[str, Any]:
    """Return telemetry summary for the Claro PBroker integration configuration screen."""
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    sync_state = IntegrationSyncState.objects.filter(key=CLOSED_SYNC_STATE_KEY).first()
    total_synced = ClaroPBrokerClosedRecord.objects.count()
    pending_closure = ClaroPBrokerClosedRecord.objects.filter(
        correlation_status=ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS,
        portal_status="F",
        ticket_reaberto=False,
    ).count()
    review_count = ClaroPBrokerClosedRecord.objects.filter(
        correlation_status=ClaroPBrokerClosedRecord.CorrelationStatus.NEEDS_REVIEW,
    ).count()
    last_rl = (integration.config or {}).get("last_rate_limit") if isinstance(integration.config, dict) else {}
    return {
        "enabled": cfg["closed_monitor_enabled"],
        "interval_seconds": cfg["closed_monitor_interval_seconds"],
        "last_sync_at": sync_state.last_success_at if sync_state else None,
        "last_error": sync_state.last_error if sync_state else "",
        "last_error_at": sync_state.last_error_at if sync_state else None,
        "failure_count": sync_state.failure_count if sync_state else 0,
        "total_synced": total_synced,
        "pending_closure_count": pending_closure,
        "review_count": review_count,
        "portal_closed_url": DEFAULT_CLOSED_PORTAL_URL,
        "rate_limit": last_rl if isinstance(last_rl, dict) else {},
    }
