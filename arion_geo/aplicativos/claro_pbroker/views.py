"""Operational panel views for Claro PBroker RECs (RBAC + Data Scope enforced)."""

from __future__ import annotations

from datetime import datetime, time as dt_time

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.views.decorators.http import require_GET, require_POST

from aplicativos.integracoes.models import IntegrationSyncState

from .forms import (
    ClaroPBrokerClassifyForm,
    ClaroPBrokerDiscardForm,
    ClaroPBrokerManualTicketForm,
)
from .models import (
    ClaroPBrokerEmailConfig,
    ClaroPBrokerJobRequest,
    ClaroPBrokerOrigin,
    ClaroPBrokerProject,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .services.config_service import (
    effective_claro_pbroker_config,
    get_claro_pbroker_integration,
)
from .services.email_service import (
    dispatch_solicitation_email,
    render_solicitation_email,
    resolve_recipients_for_record,
)
from .services.normalization import canonical_name_for_project_code, scope_pbroker_queryset
from .services.registration_service import register_ticket_on_claro
from .services.state_machine import record_pbroker_event
from .services.worker_service import SYNC_STATE_KEY, enqueue_job_request, worker_health_summary

MAX_BATCH_RECS = 25
PAGE_SIZE = 50


def _require_perm(request, perm: str):
    if not request.user.has_perm(perm):
        raise PermissionDenied


def _scoped_record_or_404(user, rec_id: str) -> ClaroPBrokerRecord:
    return get_object_or_404(scope_pbroker_queryset(user), rec_id=rec_id)


def _apply_filters(queryset, params):
    search = str(params.get("q") or "").strip()
    project = str(params.get("project") or "").strip()
    client = str(params.get("client") or "").strip()
    state = str(params.get("state") or "").strip()
    date_from_raw = str(params.get("date_from") or "").strip()
    date_to_raw = str(params.get("date_to") or "").strip()
    include_historical = str(params.get("historical") or "1").strip() != "0"

    if not include_historical:
        queryset = queryset.filter(is_historical_import=False)
    if search:
        queryset = queryset.filter(
            Q(rec_id__icontains=search)
            | Q(recovery_number__icontains=search)
            | Q(client_raw__icontains=search)
            | Q(claro_designation__icontains=search)
            | Q(operator_designation__icontains=search)
            | Q(otrs_ticket_number__icontains=search)
            | Q(operator_ticket_external__icontains=search)
            | Q(symptom__icontains=search)
        )
    if project:
        queryset = queryset.filter(project_code=project)
    if client:
        queryset = queryset.filter(client_raw__iexact=client)
    if state:
        queryset = queryset.filter(state=state)

    tz = timezone.get_current_timezone()
    d_from = parse_date(date_from_raw) if date_from_raw else None
    if d_from:
        start_dt = timezone.make_aware(datetime.combine(d_from, dt_time.min), tz)
        queryset = queryset.filter(collected_at__gte=start_dt)
    d_to = parse_date(date_to_raw) if date_to_raw else None
    if d_to:
        end_dt = timezone.make_aware(datetime.combine(d_to, dt_time.max), tz)
        queryset = queryset.filter(collected_at__lte=end_dt)

    return queryset, {
        "q": search,
        "project": project,
        "client": client,
        "state": state,
        "date_from": date_from_raw,
        "date_to": date_to_raw,
        "historical": "1" if include_historical else "0",
    }


def _kpi_counts(scoped_qs) -> dict:
    return scoped_qs.aggregate(
        total=Count("pk"),
        awaiting_action=Count(
            "pk",
            filter=Q(
                state__in=(
                    ClaroPBrokerState.COLLECTED,
                    ClaroPBrokerState.AWAITING_SEND,
                    ClaroPBrokerState.AWAITING_CONFIRMATION,
                ),
                is_historical_import=False,
            ),
        ),
        in_progress=Count(
            "pk",
            filter=Q(
                state__in=(
                    ClaroPBrokerState.EMAIL_SENT,
                    ClaroPBrokerState.AWAITING_OTRS_TICKET,
                    ClaroPBrokerState.TICKET_LOCATED,
                    ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
                    ClaroPBrokerState.REGISTERING,
                ),
                is_historical_import=False,
            ),
        ),
        registered=Count("pk", filter=Q(state=ClaroPBrokerState.REGISTERED)),
        attention=Count(
            "pk",
            filter=Q(
                state__in=(
                    ClaroPBrokerState.RECOVERABLE_FAILURE,
                    ClaroPBrokerState.NEEDS_INTERVENTION,
                ),
                is_historical_import=False,
            ),
        ),
    )


@login_required
@require_GET
def index(request):
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    sync_state = IntegrationSyncState.objects.filter(key=SYNC_STATE_KEY).first()
    worker = worker_health_summary()

    scoped = scope_pbroker_queryset(request.user)
    kpis = _kpi_counts(scoped)
    filtered, filters = _apply_filters(scoped.select_related("owner"), request.GET)

    paginator = Paginator(filtered, PAGE_SIZE)
    page_obj = paginator.get_page(request.GET.get("page"))

    clients = list(
        scoped.exclude(client_raw="")
        .values_list("client_raw", flat=True)
        .distinct()
        .order_by("client_raw")[:120]
    )

    return render(
        request,
        "claro_pbroker/index.html",
        {
            "integration": integration,
            "cfg": cfg,
            "sync_state": sync_state,
            "worker": worker,
            "kpis": kpis,
            "page_obj": page_obj,
            "filters": filters,
            "clients": clients,
            "project_choices": ClaroPBrokerProject.choices,
            "state_choices": ClaroPBrokerState.choices,
            "can_operate": request.user.has_perm("claro_pbroker.operate_pbroker_recs"),
            "can_discard": request.user.has_perm("claro_pbroker.discard_pbroker_recs"),
            "can_view_integrations": request.user.has_perm("configuracoes.view_integrations"),
            "can_run_integrations": request.user.has_perm("configuracoes.run_integrations"),
        },
    )


@login_required
@require_GET
def summary_api(request):
    """Lightweight controlled polling endpoint for operational panel updates."""
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    scoped = scope_pbroker_queryset(request.user)
    kpis = _kpi_counts(scoped)
    worker = worker_health_summary()
    sync_state = IntegrationSyncState.objects.filter(key=SYNC_STATE_KEY).first()
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    return JsonResponse({
        "kpis": kpis,
        "worker_alive": worker["worker_alive"],
        "pbroker_running": worker["pbroker_running"],
        "paused": cfg["paused"],
        "simulation_mode": cfg["simulation_mode"],
        "last_collect_at": (
            timezone.localtime(sync_state.last_success_at).strftime("%d/%m/%Y %H:%M:%S")
            if sync_state and sync_state.last_success_at
            else None
        ),
        "server_time": timezone.localtime(timezone.now()).strftime("%H:%M:%S"),
    })


@login_required
@require_GET
def detail(request, rec_id: str):
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    record = _scoped_record_or_404(request.user, rec_id)
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    to_list, cc_list, recipient_error = resolve_recipients_for_record(record)
    email_preview = render_solicitation_email(record)
    events = list(record.events.select_related("actor", "run")[:40])
    dispatches = list(record.email_dispatches.select_related("triggered_by")[:15])
    return render(
        request,
        "claro_pbroker/detail.html",
        {
            "rec": record,
            "integration": integration,
            "cfg": cfg,
            "email_preview": email_preview,
            "recipients_to": to_list,
            "recipients_cc": cc_list,
            "recipient_error": recipient_error,
            "events": events,
            "dispatches": dispatches,
            "classify_form": ClaroPBrokerClassifyForm(initial={"project_code": record.project_code}),
            "ticket_form": ClaroPBrokerManualTicketForm(initial={"ticket_number": record.otrs_ticket_number}),
            "discard_form": ClaroPBrokerDiscardForm(),
            "can_operate": request.user.has_perm("claro_pbroker.operate_pbroker_recs"),
            "can_discard": request.user.has_perm("claro_pbroker.discard_pbroker_recs"),
            "can_view_integrations": request.user.has_perm("configuracoes.view_integrations"),
        },
    )


@login_required
@require_POST
def batch_action(request):
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    _require_perm(request, "claro_pbroker.operate_pbroker_recs")
    action = str(request.POST.get("batch_action") or "").strip()
    rec_ids = list(dict.fromkeys(str(item).strip() for item in request.POST.getlist("rec_ids") if str(item).strip()))
    if not rec_ids:
        messages.warning(request, "Selecione ao menos uma REC para executar a ação em lote.")
        return redirect("claro_pbroker:index")
    if len(rec_ids) > MAX_BATCH_RECS:
        messages.error(request, f"Limite operacional de {MAX_BATCH_RECS} RECs por ação em lote.")
        return redirect("claro_pbroker:index")

    scoped_records = list(scope_pbroker_queryset(request.user).filter(rec_id__in=rec_ids))
    if not scoped_records:
        messages.error(request, "Nenhuma REC autorizada no seu escopo foi encontrada na seleção.")
        return redirect("claro_pbroker:index")

    ok_count = 0
    skip_count = 0
    integration = get_claro_pbroker_integration()

    for rec in scoped_records:
        if action == "assign_me":
            rec.owner = request.user
            rec.save(update_fields=("owner", "updated_at"))
            record_pbroker_event(
                record=rec,
                action="OWNER_ASSIGNED",
                previous_state=rec.state,
                new_state=rec.state,
                actor=request.user,
                request=request,
                justification="Responsabilidade operacional assumida em lote.",
            )
            ok_count += 1
        elif action == "approve_send":
            res = dispatch_solicitation_email(
                rec,
                integration=integration,
                origin=ClaroPBrokerOrigin.MANUAL,
                actor=request.user,
                request=request,
            )
            if res.get("ok"):
                ok_count += 1
            else:
                skip_count += 1
        elif action == "reprocess":
            if rec.is_terminal or rec.is_historical_import:
                skip_count += 1
                continue
            enqueue_job_request(
                ClaroPBrokerJobRequest.JobType.REPROCESS_RECORD,
                target_record=rec,
                requested_by=request.user,
            )
            record_pbroker_event(
                record=rec,
                action="REPROCESS_REQUESTED",
                previous_state=rec.state,
                new_state=rec.state,
                actor=request.user,
                request=request,
                justification="Reprocessamento controlado solicitado em lote.",
            )
            ok_count += 1
        else:
            messages.error(request, "Ação em lote inválida.")
            return redirect("claro_pbroker:index")

    messages.success(
        request,
        f"Ação em lote concluída: {ok_count} processada(s)"
        + (f", {skip_count} ignorada(s) ou bloqueada(s)." if skip_count else "."),
    )
    return redirect("claro_pbroker:index")


@login_required
@require_POST
def assign_owner(request, rec_id: str):
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    _require_perm(request, "claro_pbroker.operate_pbroker_recs")
    rec = _scoped_record_or_404(request.user, rec_id)
    rec.owner = request.user
    rec.save(update_fields=("owner", "updated_at"))
    record_pbroker_event(
        record=rec,
        action="OWNER_ASSIGNED",
        previous_state=rec.state,
        new_state=rec.state,
        actor=request.user,
        request=request,
        justification="Analista assumiu a responsabilidade pela REC.",
    )
    messages.success(request, f"Você assumiu a REC {rec.rec_id}.")
    return redirect("claro_pbroker:detail", rec_id=rec.rec_id)


@login_required
@require_POST
def classify_record(request, rec_id: str):
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    _require_perm(request, "claro_pbroker.operate_pbroker_recs")
    rec = _scoped_record_or_404(request.user, rec_id)
    if rec.is_terminal:
        messages.warning(request, "RECs concluídas ou canceladas não podem ser reclassificadas.")
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    form = ClaroPBrokerClassifyForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Projeto selecionado inválido.")
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    new_code = form.cleaned_data["project_code"]
    new_canonical = canonical_name_for_project_code(new_code)
    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=rec.pk)
        previous_state = locked.state
        old_project = locked.canonical_project
        locked.project_code = new_code
        locked.canonical_project = new_canonical
        if locked.state == ClaroPBrokerState.AWAITING_CONFIRMATION:
            locked.state = ClaroPBrokerState.AWAITING_SEND
        locked.save(update_fields=("project_code", "canonical_project", "state", "updated_at"))
        record_pbroker_event(
            record=locked,
            action="PROJECT_CLASSIFIED",
            previous_state=previous_state,
            new_state=locked.state,
            actor=request.user,
            request=request,
            justification=form.cleaned_data.get("justification") or f"Projeto alterado de {old_project} para {new_canonical}.",
            metadata={"old_project": old_project, "new_project": new_canonical, "project_code": new_code},
        )
    messages.success(request, f"REC {rec.rec_id} classificada para {new_canonical}.")
    return redirect("claro_pbroker:detail", rec_id=rec.rec_id)


@login_required
@require_POST
def approve_and_send(request, rec_id: str):
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    _require_perm(request, "claro_pbroker.operate_pbroker_recs")
    rec = _scoped_record_or_404(request.user, rec_id)
    if request.POST.get("confirm_send") != "yes":
        messages.error(request, "Confirme explicitamente o envio da solicitação de tratativa.")
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    allow_reconciled = request.POST.get("allow_reconciled_resend") == "yes"
    result = dispatch_solicitation_email(
        rec,
        origin=ClaroPBrokerOrigin.MANUAL,
        actor=request.user,
        request=request,
        allow_reconciled_resend=allow_reconciled,
    )
    if result.get("ok"):
        mode_note = " (modo simulação)" if result.get("status") == "simulated" else ""
        messages.success(request, f"Solicitação de tratativa da REC {rec.rec_id} registrada com sucesso{mode_note}.")
    else:
        messages.error(request, result.get("message") or "Não foi possível enviar a solicitação.")
    return redirect("claro_pbroker:detail", rec_id=rec.rec_id)


@login_required
@require_POST
def approve_and_register(request, rec_id: str):
    """Explicit human approval to submit/confirm ticket registration on Claro."""
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    _require_perm(request, "claro_pbroker.operate_pbroker_recs")
    rec = _scoped_record_or_404(request.user, rec_id)
    if request.POST.get("confirm_register") != "yes":
        messages.error(request, "Confirme explicitamente o registro do Ticket OTRS no Portal Claro.")
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    result = register_ticket_on_claro(
        rec,
        actor=request.user,
        request=request,
    )
    if result.get("ok"):
        messages.success(request, f"Registro do Ticket OTRS {rec.otrs_ticket_number} confirmado para a REC {rec.rec_id}.")
    else:
        messages.error(request, result.get("message") or "Não foi possível registrar o chamado na Claro.")
    return redirect("claro_pbroker:detail", rec_id=rec.rec_id)


@login_required
@require_POST
def set_manual_ticket(request, rec_id: str):
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    _require_perm(request, "claro_pbroker.operate_pbroker_recs")
    rec = _scoped_record_or_404(request.user, rec_id)
    if rec.is_terminal:
        messages.warning(request, "REC em estado final não aceita alteração de Ticket OTRS.")
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    form = ClaroPBrokerManualTicketForm(request.POST)
    if not form.is_valid():
        messages.error(request, form.errors.get("ticket_number", ["Ticket OTRS inválido."])[0])
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    ticket_number = form.cleaned_data["ticket_number"]
    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=rec.pk)
        previous_state = locked.state
        locked.otrs_ticket_number = ticket_number
        locked.otrs_located_at = timezone.now()
        locked.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        locked.failed_stage = ClaroPBrokerRecord.FailedStage.NONE
        locked.last_error = ""
        locked.last_error_code = ""
        locked.next_attempt_at = None
        locked.save(update_fields=(
            "otrs_ticket_number",
            "otrs_located_at",
            "state",
            "failed_stage",
            "last_error",
            "last_error_code",
            "next_attempt_at",
            "updated_at",
        ))
        record_pbroker_event(
            record=locked,
            action="OTRS_TICKET_SET_MANUAL",
            previous_state=previous_state,
            new_state=locked.state,
            actor=request.user,
            request=request,
            justification=form.cleaned_data.get("justification") or f"Ticket OTRS {ticket_number} vinculado manualmente para reconciliação.",
            metadata={"ticket_number": ticket_number},
        )
    messages.success(request, f"Ticket OTRS {ticket_number} vinculado à REC {rec.rec_id}. Pronta para registro controlado na Claro.")
    return redirect("claro_pbroker:detail", rec_id=rec.rec_id)


@login_required
@require_POST
def request_reprocess(request, rec_id: str):
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    _require_perm(request, "claro_pbroker.operate_pbroker_recs")
    rec = _scoped_record_or_404(request.user, rec_id)
    if rec.is_terminal or rec.is_historical_import:
        messages.warning(request, "RECs concluídas, canceladas ou históricas importadas não entram na fila automática.")
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=rec.pk)
        previous = locked.state
        if locked.state == ClaroPBrokerState.NEEDS_INTERVENTION:
            if locked.has_otrs_ticket:
                locked.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
            elif locked.email_sent_at:
                locked.state = ClaroPBrokerState.AWAITING_OTRS_TICKET
            else:
                locked.state = ClaroPBrokerState.AWAITING_CONFIRMATION
            locked.next_attempt_at = None
            locked.last_error = ""
            locked.last_error_code = ""
            locked.save(update_fields=("state", "next_attempt_at", "last_error", "last_error_code", "updated_at"))
        job = enqueue_job_request(
            ClaroPBrokerJobRequest.JobType.REPROCESS_RECORD,
            target_record=locked,
            requested_by=request.user,
        )
        record_pbroker_event(
            record=locked,
            action="REPROCESS_REQUESTED",
            previous_state=previous,
            new_state=locked.state,
            actor=request.user,
            request=request,
            justification=f"Reprocessamento controlado enfileirado (job #{job.pk}).",
            metadata={"job_id": job.pk},
        )
    messages.success(request, f"Reprocessamento controlado da REC {rec.rec_id} enfileirado (#{job.pk}) para o Worker.")
    return redirect("claro_pbroker:detail", rec_id=rec.rec_id)


@login_required
@require_POST
def discard_record(request, rec_id: str):
    """Logical cancellation/discard only — physical deletion is never allowed."""
    _require_perm(request, "claro_pbroker.view_pbroker_recs")
    _require_perm(request, "claro_pbroker.discard_pbroker_recs")
    rec = _scoped_record_or_404(request.user, rec_id)
    if rec.state == ClaroPBrokerState.REGISTERED:
        messages.error(request, "REC já registrada na Claro não pode ser descartada.")
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    form = ClaroPBrokerDiscardForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Informe uma justificativa válida (mínimo de 5 caracteres) para cancelar/descartar.")
        return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
    reason = form.cleaned_data["reason"]
    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=rec.pk)
        previous = locked.state
        locked.state = ClaroPBrokerState.DISCARDED
        locked.discard_reason = reason
        locked.discarded_by = request.user
        locked.discarded_at = timezone.now()
        locked.next_attempt_at = None
        locked.save(update_fields=(
            "state", "discard_reason", "discarded_by", "discarded_at", "next_attempt_at", "updated_at",
        ))
        record_pbroker_event(
            record=locked,
            action="DISCARDED",
            previous_state=previous,
            new_state=ClaroPBrokerState.DISCARDED,
            actor=request.user,
            request=request,
            justification=reason,
            audit_description=f"REC {locked.rec_id} cancelada/descartada com auditoria",
        )
    messages.success(request, f"REC {rec.rec_id} cancelada/descartada com registro em auditoria (registro preservado).")
    return redirect("claro_pbroker:detail", rec_id=rec.rec_id)
