"""Asynchronous worker orchestration for Claro PBroker integrated into integration_worker."""

from __future__ import annotations

from datetime import timedelta
import logging
import time
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from aplicativos.auditoria.services import AuditService
from aplicativos.integracoes.models import (
    Integration,
    IntegrationLease,
    IntegrationRun,
    IntegrationSyncState,
)
from aplicativos.integracoes.services.errors import IntegrationError
from aplicativos.integracoes.services.sync_lock import LEASE_SECONDS, Lease

from ..clients.claro_portal import ClaroPBrokerError
from ..models import (
    AUTOMATED_RESPONSIBLE_LABEL,
    ClaroPBrokerEmailConfig,
    ClaroPBrokerJobRequest,
    ClaroPBrokerOrigin,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .collection_service import persist_collected_recs
from .config_service import (
    build_claro_portal_client,
    effective_claro_pbroker_config,
    get_claro_pbroker_integration,
)
from .email_service import dispatch_solicitation_email
from .otrs_locator import locate_otrs_ticket_for_record
from .registration_service import register_ticket_on_claro
from .state_machine import mark_recoverable_or_intervention, record_pbroker_event

logger = logging.getLogger(__name__)

LEASE_KEY = "claro_pbroker"
SYNC_STATE_KEY = "claro_pbroker"


def enqueue_job_request(
    job_type: str,
    *,
    target_record: ClaroPBrokerRecord | None = None,
    payload: dict[str, Any] | None = None,
    requested_by=None,
) -> ClaroPBrokerJobRequest:
    return ClaroPBrokerJobRequest.objects.create(
        job_type=job_type,
        status=ClaroPBrokerJobRequest.Status.PENDING,
        target_record=target_record,
        payload=payload or {},
        requested_by=requested_by if getattr(requested_by, "is_authenticated", False) else None,
    )


def recover_interrupted_executions(*, stale_minutes: int = 10, now=None) -> dict[str, int]:
    """Recover records and job requests left mid-flight after an abrupt worker restart.

    - REGISTERING records older than stale_minutes transition safely to
      NEEDS_INTERVENTION (never blindly re-submitting a potentially committed POST!).
    - RUNNING jobs older than stale_minutes are marked FAILED so the queue unblocks.
    """
    current = now or timezone.now()
    cutoff = current - timedelta(minutes=max(1, int(stale_minutes)))
    recovered_records = 0
    recovered_jobs = 0

    stuck_records = list(
        ClaroPBrokerRecord.objects.filter(
            state=ClaroPBrokerState.REGISTERING,
            updated_at__lte=cutoff,
            is_historical_import=False,
        )
    )
    for rec in stuck_records:
        with transaction.atomic():
            locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=rec.pk)
            if locked.state != ClaroPBrokerState.REGISTERING:
                continue
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                error_message="Worker reiniciado durante submissão à Claro; verificar origem antes de reprocessar.",
                error_code="worker_interrupted_registering",
                force_intervention=True,
            )
            recovered_records += 1

    stuck_jobs = ClaroPBrokerJobRequest.objects.filter(
        status=ClaroPBrokerJobRequest.Status.RUNNING,
        started_at__lte=cutoff,
    )
    recovered_jobs = stuck_jobs.update(
        status=ClaroPBrokerJobRequest.Status.FAILED,
        error_message="Execução interrompida antes da conclusão; solicite nova execução se necessário.",
        finished_at=current,
    )
    return {"recovered_records": recovered_records, "recovered_jobs": recovered_jobs}


def run_claro_pbroker_cycle(
    *,
    portal_client=None,
    otrs_client=None,
    email_connection=None,
    force: bool = False,
    collect_only: bool = False,
    target_record_id: int | None = None,
    requested_by=None,
    job_request: ClaroPBrokerJobRequest | None = None,
) -> dict[str, Any]:
    """Execute one isolated, lease-protected Claro PBroker operational cycle."""
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    now = timezone.now()

    if not force and (not integration.enabled or cfg["paused"]):
        return {"skipped": True, "reason": "paused_or_disabled"}

    lease = Lease(LEASE_KEY)
    if not lease.acquire():
        return {"skipped": True, "reason": "lease_busy"}

    stop_hb, hb_thread = lease.keep_alive()
    sync_state, _ = IntegrationSyncState.objects.get_or_create(key=SYNC_STATE_KEY)
    sync_state.last_started_at = now
    sync_state.save(update_fields=("last_started_at", "updated_at"))

    operation = (
        IntegrationRun.Operation.CLARO_COLLECT
        if collect_only
        else IntegrationRun.Operation.CLARO_CYCLE
    )
    run = IntegrationRun.objects.create(
        integration=integration,
        operation=operation,
        status=IntegrationRun.Status.RUNNING,
        triggered_by=requested_by if getattr(requested_by, "is_authenticated", False) else None,
    )
    if job_request is not None:
        job_request.status = ClaroPBrokerJobRequest.Status.RUNNING
        job_request.started_at = now
        job_request.run = run
        job_request.save(update_fields=("status", "started_at", "run"))

    started_perf = time.perf_counter()
    summary: dict[str, Any] = {
        "collected_found": 0,
        "collected_created": 0,
        "collected_updated": 0,
        "collected_blocked": 0,
        "emails_sent": 0,
        "otrs_located": 0,
        "otrs_ambiguous": 0,
        "otrs_expired": 0,
        "claro_registered": 0,
        "failures": 0,
        "recovered_records": 0,
        "simulation_mode": cfg["simulation_mode"],
    }

    try:
        recovery = recover_interrupted_executions(now=now)
        summary["recovered_records"] = recovery["recovered_records"]

        own_client = portal_client is None
        client = build_claro_portal_client(integration, client_override=portal_client)
        try:
            if own_client:
                client.__enter__()

            # 1. Coleta de RECs (ou salto se reprocessamento de registro específico)
            if target_record_id is None:
                raw_items = client.list_recs()
                col_result = persist_collected_recs(
                    raw_items,
                    portal_client=client,
                    otrs_client=otrs_client,
                    integration=integration,
                    origin=(
                        ClaroPBrokerOrigin.MANUAL
                        if requested_by is not None
                        else ClaroPBrokerOrigin.AUTOMATIC
                    ),
                    actor=requested_by,
                    actor_label=(
                        (requested_by.get_full_name() or requested_by.get_username())
                        if requested_by and getattr(requested_by, "is_authenticated", False)
                        else AUTOMATED_RESPONSIBLE_LABEL
                    ),
                    run=run,
                )
                summary["collected_found"] = col_result["found"]
                summary["collected_created"] = col_result["created"]
                summary["collected_updated"] = col_result["updated"]
                summary["collected_blocked"] = col_result.get("blocked", 0)
                summary["failures"] += len(col_result["errors"])

            if not collect_only:
                batch_limit = max(1, cfg["max_concurrency"] * 10)
                base_qs = ClaroPBrokerRecord.objects.filter(
                    is_historical_import=False,
                ).exclude(state=ClaroPBrokerState.BLOCKED_DESIGNATION)
                if not cfg["simulation_mode"]:
                    base_qs = base_qs.exclude(legacy_source="simulation")
                if target_record_id is not None:
                    base_qs = base_qs.filter(pk=target_record_id)

                auto_enabled_projects = set(
                    ClaroPBrokerEmailConfig.objects.filter(
                        active=True,
                        auto_send_enabled=True,
                    ).values_list("project_code", flat=True)
                )

                # 2. Envio de e-mails para RECs AWAITING_SEND (e retry recuperável de e-mail)
                email_due = list(
                    base_qs.filter(
                        Q(state=ClaroPBrokerState.AWAITING_SEND)
                        | Q(
                            state=ClaroPBrokerState.RECOVERABLE_FAILURE,
                            failed_stage=ClaroPBrokerRecord.FailedStage.EMAIL,
                            next_attempt_at__lte=timezone.now(),
                        )
                    ).order_by("collected_at", "pk")[:batch_limit]
                )
                for rec in email_due:
                    if target_record_id is None:
                        if cfg["operation_mode"] != "automatic":
                            continue
                        if rec.project_code not in auto_enabled_projects:
                            continue
                    res = dispatch_solicitation_email(
                        rec,
                        integration=integration,
                        origin=(
                            ClaroPBrokerOrigin.MANUAL
                            if requested_by is not None
                            else ClaroPBrokerOrigin.AUTOMATIC
                        ),
                        actor=requested_by,
                        run=run,
                        connection_override=email_connection,
                        portal_client=client,
                        otrs_client=otrs_client,
                    )
                    if res.get("ok"):
                        summary["emails_sent"] += 1
                    elif res.get("status") not in {
                        "duplicate_prevented",
                        "blocked_historical",
                        "blocked_ineligible_designation",
                    }:
                        summary["failures"] += 1

                # 3. Localização OTRS somente leitura
                otrs_due = list(
                    base_qs.filter(
                        state__in=(
                            ClaroPBrokerState.EMAIL_SENT,
                            ClaroPBrokerState.AWAITING_OTRS_TICKET,
                        ),
                        otrs_ticket_number="",
                        operator_ticket_external="",
                    ).order_by("email_sent_at", "pk")[:batch_limit]
                )
                for rec in otrs_due:
                    loc = locate_otrs_ticket_for_record(
                        rec,
                        otrs_client=otrs_client,
                        window_minutes=cfg["otrs_window_minutes"],
                        sender_hint=cfg.get("email_sender_hint", "arion"),
                        simulation_mode=cfg["simulation_mode"],
                        run=run,
                        actor=requested_by,
                    )
                    if loc.get("status") == "located":
                        summary["otrs_located"] += 1
                    elif loc.get("status") == "ambiguous":
                        summary["otrs_ambiguous"] += 1
                    elif loc.get("status") == "expired":
                        summary["otrs_expired"] += 1

                # 4. Registro na Claro (reaproveitando o mesmo client autenticado!)
                register_due = list(
                    base_qs.filter(
                        Q(
                            state__in=(
                                ClaroPBrokerState.TICKET_LOCATED,
                                ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
                            )
                        )
                        | Q(
                            state=ClaroPBrokerState.RECOVERABLE_FAILURE,
                            failed_stage=ClaroPBrokerRecord.FailedStage.REGISTER,
                            next_attempt_at__lte=timezone.now(),
                        )
                    )
                    .exclude(otrs_ticket_number="")
                    .order_by("otrs_located_at", "pk")[:batch_limit]
                )
                for rec in register_due:
                    if cfg["operation_mode"] != "automatic" and target_record_id is None:
                        continue
                    reg = register_ticket_on_claro(
                        rec,
                        portal_client=client,
                        integration=integration,
                        actor=requested_by,
                        run=run,
                    )
                    if reg.get("ok"):
                        summary["claro_registered"] += 1
                    else:
                        summary["failures"] += 1
        finally:
            if own_client:
                client.close()

        elapsed_ms = max(0, int((time.perf_counter() - started_perf) * 1000))
        finished = timezone.now()
        run.status = (
            IntegrationRun.Status.PARTIAL
            if summary["failures"] > 0
            else IntegrationRun.Status.SUCCESS
        )
        run.finished_at = finished
        run.duration_ms = elapsed_ms
        run.records_found = summary["collected_found"]
        run.records_created = summary["collected_created"]
        run.records_updated = summary["collected_updated"] + summary["claro_registered"]
        run.records_failed = summary["failures"]
        run.records_processed = (
            summary["collected_created"]
            + summary["emails_sent"]
            + summary["otrs_located"]
            + summary["claro_registered"]
        )
        run.message = (
            f"Coletadas={summary['collected_created']} · E-mails={summary['emails_sent']} · "
            f"OTRS={summary['otrs_located']} · Claro={summary['claro_registered']}"
            + (" · [SIMULAÇÃO]" if cfg["simulation_mode"] else "")
        )[:240]
        run.save()

        sync_state.last_success_at = finished
        sync_state.last_error_at = None
        sync_state.last_error = ""
        sync_state.failure_count = 0
        sync_state.last_duration_ms = elapsed_ms
        sync_state.records_count = ClaroPBrokerRecord.objects.count()
        sync_state.save()

        integration.status = Integration.Status.CONNECTED
        integration.last_success_at = finished
        integration.last_read_at = finished
        integration.last_latency_ms = elapsed_ms
        integration.last_error = ""
        integration.save(update_fields=(
            "status", "last_success_at", "last_read_at", "last_latency_ms", "last_error", "updated_at",
        ))

        if job_request is not None:
            job_request.status = ClaroPBrokerJobRequest.Status.COMPLETED
            job_request.result_summary = summary
            job_request.finished_at = finished
            job_request.save(update_fields=("status", "result_summary", "finished_at"))

        return {"skipped": False, "run_id": run.pk, **summary}

    except Exception as exc:
        elapsed_ms = max(0, int((time.perf_counter() - started_perf) * 1000))
        finished = timezone.now()
        safe_msg = (
            exc.safe_message
            if isinstance(exc, (IntegrationError, ClaroPBrokerError))
            else f"Falha sanitizada no ciclo Claro PBroker ({type(exc).__name__})."
        )[:240]
        run.status = IntegrationRun.Status.FAILED
        run.finished_at = finished
        run.duration_ms = elapsed_ms
        run.message = safe_msg
        run.save(update_fields=("status", "finished_at", "duration_ms", "message"))

        sync_state.last_error_at = finished
        sync_state.last_error = safe_msg
        sync_state.failure_count = min(int(sync_state.failure_count or 0) + 1, 10)
        sync_state.last_duration_ms = elapsed_ms
        sync_state.save(update_fields=(
            "last_error_at", "last_error", "failure_count", "last_duration_ms", "updated_at",
        ))

        integration.status = Integration.Status.UNAVAILABLE
        integration.last_error_at = finished
        integration.last_error = safe_msg
        integration.save(update_fields=("status", "last_error_at", "last_error", "updated_at"))

        if job_request is not None:
            job_request.status = ClaroPBrokerJobRequest.Status.FAILED
            job_request.error_message = safe_msg
            job_request.finished_at = finished
            job_request.save(update_fields=("status", "error_message", "finished_at"))

        AuditService.record(
            user=requested_by if getattr(requested_by, "is_authenticated", False) else None,
            category="INTEGRATION",
            action="CLARO_PBROKER_CYCLE_FAILED",
            module="Claro PBroker",
            description=safe_msg,
            obj=integration,
            result="FAILED",
            metadata={"error_type": type(exc).__name__, "duration_ms": elapsed_ms},
        )
        return {"skipped": False, "failed": True, "error": safe_msg, "run_id": run.pk}
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2)
        lease.release()


def worker_tick(*, now=None, portal_client=None, otrs_client=None, email_connection=None) -> dict[str, Any] | None:
    """Periodic entrypoint called by integration_worker (non-blocking for other integrations)."""
    current = now or timezone.now()
    integration = Integration.objects.filter(key=Integration.Key.CLARO_PBROKER).first()
    if integration is None:
        return None
    cfg = effective_claro_pbroker_config(integration)

    # First check explicit queued job requests (manual collect / controlled reprocess / closed sync)
    pending_job = (
        ClaroPBrokerJobRequest.objects.filter(status=ClaroPBrokerJobRequest.Status.PENDING)
        .order_by("created_at", "pk")
        .first()
    )
    if pending_job is not None:
        if pending_job.job_type == ClaroPBrokerJobRequest.JobType.SYNC_CLOSED:
            from .closed_monitor import sync_closed_recs

            return sync_closed_recs(
                portal_client=portal_client,
                force=True,
                requested_by=pending_job.requested_by,
                job_request=pending_job,
            )
        if cfg["paused"]:
            return {"skipped": True, "reason": "paused"}
        return run_claro_pbroker_cycle(
            portal_client=portal_client,
            otrs_client=otrs_client,
            email_connection=email_connection,
            force=True,
            collect_only=(pending_job.job_type == ClaroPBrokerJobRequest.JobType.COLLECT),
            target_record_id=pending_job.target_record_id,
            requested_by=pending_job.requested_by,
            job_request=pending_job,
        )

    if not integration.enabled or cfg["paused"]:
        return None

    sync_state, _ = IntegrationSyncState.objects.get_or_create(key=SYNC_STATE_KEY)
    if sync_state.last_error_at and sync_state.failure_count:
        backoff_mins = min(30, cfg["backoff_base_minutes"] * (2 ** min(sync_state.failure_count - 1, 4)))
        if current < sync_state.last_error_at + timedelta(minutes=backoff_mins):
            return None
    elif sync_state.last_success_at:
        if current < sync_state.last_success_at + timedelta(seconds=cfg["collect_interval_seconds"]):
            return None

    return run_claro_pbroker_cycle(
        portal_client=portal_client,
        otrs_client=otrs_client,
        email_connection=email_connection,
    )


def clear_paused_pending_jobs(actor=None) -> int:
    """Cancel pending queue jobs when operator halts Claro PBroker executions."""
    now = timezone.now()
    return ClaroPBrokerJobRequest.objects.filter(
        status=ClaroPBrokerJobRequest.Status.PENDING,
    ).update(
        status=ClaroPBrokerJobRequest.Status.CANCELLED,
        error_message="Cancelado ao interromper novas execuções do Claro PBroker.",
        finished_at=now,
    )


def worker_health_summary() -> dict[str, Any]:
    now = timezone.now()
    worker_lease = IntegrationLease.objects.filter(key="worker").first()
    pbroker_lease = IntegrationLease.objects.filter(key=LEASE_KEY).first()
    return {
        "worker_alive": bool(worker_lease and worker_lease.expires_at > now),
        "worker_heartbeat_at": worker_lease.heartbeat_at if worker_lease else None,
        "pbroker_running": bool(pbroker_lease and pbroker_lease.expires_at > now and pbroker_lease.owner_token),
        "pbroker_heartbeat_at": pbroker_lease.heartbeat_at if pbroker_lease else None,
        "lease_seconds": LEASE_SECONDS,
    }
