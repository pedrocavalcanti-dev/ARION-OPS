"""Central de Integrações views for Claro PBroker (Configuration, Diagnostics, Operation)."""

from __future__ import annotations

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db.models import Count, Q
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from aplicativos.auditoria.services import AuditService
from aplicativos.configuracoes.access_control import is_system_admin
from aplicativos.integracoes.models import (
    ExternalAPIIntegration,
    Integration,
    IntegrationRun,
    IntegrationSyncState,
)
from aplicativos.integracoes.services.errors import IntegrationError
from aplicativos.integracoes.services.secrets import get_secret_protector

from .forms import ClaroPBrokerConfigurationForm, ClaroPBrokerProjectEmailForm
from .models import (
    ClaroPBrokerEmailConfig,
    ClaroPBrokerJobRequest,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .services.closed_monitor import closed_monitor_summary
from .services.config_service import (
    build_claro_portal_client,
    claro_pbroker_env_notice,
    custom_smtp_password_configured,
    effective_claro_pbroker_config,
    get_claro_pbroker_integration,
)
from .services.normalization import canonical_name_for_project_code, scope_pbroker_queryset
from .services.worker_service import (
    SYNC_STATE_KEY,
    clear_paused_pending_jobs,
    enqueue_job_request,
    worker_health_summary,
)

PENDING_STATES = (
    ClaroPBrokerState.COLLECTED,
    ClaroPBrokerState.AWAITING_SEND,
    ClaroPBrokerState.AWAITING_CONFIRMATION,
    ClaroPBrokerState.EMAIL_SENT,
    ClaroPBrokerState.AWAITING_OTRS_TICKET,
    ClaroPBrokerState.TICKET_LOCATED,
    ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
    ClaroPBrokerState.REGISTERING,
)

FAILURE_STATES = (
    ClaroPBrokerState.RECOVERABLE_FAILURE,
    ClaroPBrokerState.NEEDS_INTERVENTION,
)


def _require_any_perm(request, *perms: str):
    if not any(request.user.has_perm(p) for p in perms):
        raise PermissionDenied


def _simulated_q() -> Q:
    return Q(legacy_source="simulation") | Q(rec_id__istartswith="SIM-")


def claro_pbroker_card_summary(user) -> dict:
    """Data-scoped metrics for the Claro PBroker card on Central de Integrações home."""
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    sync_state = IntegrationSyncState.objects.filter(key=SYNC_STATE_KEY).first()
    worker = worker_health_summary()
    scoped_all = scope_pbroker_queryset(user)
    simulated_count = scoped_all.filter(_simulated_q()).count()
    scoped = scoped_all if cfg["simulation_mode"] else scoped_all.exclude(_simulated_q())
    counts = scoped.aggregate(
        total=Count("pk"),
        pending=Count("pk", filter=Q(state__in=PENDING_STATES, is_historical_import=False)),
        blocked=Count("pk", filter=Q(state=ClaroPBrokerState.BLOCKED_DESIGNATION, is_historical_import=False)),
        failures=Count("pk", filter=Q(state__in=FAILURE_STATES, is_historical_import=False)),
        registered=Count("pk", filter=Q(state=ClaroPBrokerState.REGISTERED)),
    )
    last_error = (sync_state.last_error if sync_state and sync_state.last_error else integration.last_error) or ""
    if cfg["paused"]:
        op_state_label = "Pausada (execuções suspensas)"
    elif not integration.enabled:
        op_state_label = "Desabilitada"
    elif cfg["simulation_mode"]:
        op_state_label = "Ativa · Simulação"
    else:
        op_state_label = "Ativa · Real"
    return {
        "integration": integration,
        "config": cfg,
        "sync_state": sync_state,
        "worker": worker,
        "total_recs": counts["total"] or 0,
        "simulated_recs": simulated_count,
        "pending_recs": counts["pending"] or 0,
        "blocked_recs": counts["blocked"] or 0,
        "failure_recs": counts["failures"] or 0,
        "registered_recs": counts["registered"] or 0,
        "last_error": last_error,
        "op_state_label": op_state_label,
        "availability_label": integration.connection_status_display,
        "running_job": ClaroPBrokerJobRequest.objects.filter(status=ClaroPBrokerJobRequest.Status.RUNNING).exists(),
    }


def _form_error_summary(form) -> list[dict]:
    if not form or not form.errors:
        return []
    items = []
    for field_name, errors in form.errors.items():
        if field_name == "__all__":
            label = "Configuração"
        elif field_name in form.fields:
            label = str(form.fields[field_name].label or field_name)
        else:
            label = str(field_name)
        for error in errors:
            items.append({"field": field_name, "label": label, "message": str(error)})
    return items


def _detail_context(request, *, active_tab="overview", form=None):
    summary = claro_pbroker_card_summary(request.user)
    integration = summary["integration"]
    cfg = summary["config"]
    if form is None:
        form = ClaroPBrokerConfigurationForm(
            initial={
                **cfg,
                "enabled": integration.enabled,
                "username": integration.username,
                "password": "",
            }
        )
    email_configs = list(ClaroPBrokerEmailConfig.objects.order_by("project_code"))
    scoped_all = scope_pbroker_queryset(request.user)
    scoped = scoped_all if cfg["simulation_mode"] else scoped_all.exclude(_simulated_q())
    pending_records = list(
        scoped.filter(state__in=PENDING_STATES, is_historical_import=False).order_by("-collected_at")[:15]
    )
    failure_records = list(
        scoped.filter(state__in=FAILURE_STATES, is_historical_import=False).order_by("-updated_at")[:15]
    )
    runs = list(integration.runs.select_related("triggered_by")[:12])
    jobs = list(ClaroPBrokerJobRequest.objects.select_related("requested_by", "target_record")[:12])
    brevo = ExternalAPIIntegration.objects.filter(provider=ExternalAPIIntegration.Provider.BREVO).first()
    brevo_cfg = (brevo.config or {}) if brevo else {}
    brevo_smtp_ready = bool(brevo and brevo.smtp_secret_ciphertext and brevo_cfg.get("smtp_login"))
    return {
        "active_section": "integrations",
        "is_access_admin": is_system_admin(request.user),
        "administration": True,
        "integration": integration,
        "pbroker": summary,
        "closed_monitor": closed_monitor_summary(request.user),
        "cfg": cfg,
        "form": form,
        "form_error_summary": _form_error_summary(form),
        "email_configs": email_configs,
        "pending_records": pending_records,
        "failure_records": failure_records,
        "runs": runs,
        "jobs": jobs,
        "active_tab": active_tab,
        "env_notice": claro_pbroker_env_notice(),
        "smtp_password_configured": custom_smtp_password_configured(),
        "brevo_smtp_ready": brevo_smtp_ready,
        "brevo_smtp_login": str(brevo_cfg.get("smtp_login") or ""),
        "brevo_sender_email": str(brevo_cfg.get("sender_email") or ""),
        "can_manage": request.user.has_perm("configuracoes.manage_integrations") or request.user.has_perm("claro_pbroker.manage_pbroker_config"),
        "can_run": request.user.has_perm("configuracoes.run_integrations") or request.user.has_perm("claro_pbroker.collect_pbroker_recs"),
        "can_view_recs": request.user.has_perm("claro_pbroker.view_pbroker_recs") or request.user.has_perm("claro_pbroker.access_pbroker_panel"),
        "can_operate_recs": request.user.has_perm("claro_pbroker.operate_pbroker_recs"),
    }


@login_required
@require_GET
def claro_pbroker_detail(request):
    _require_any_perm(request, "configuracoes.view_integrations", "claro_pbroker.manage_pbroker_config")
    tab = request.GET.get("tab", "overview")
    if tab not in {"overview", "configuration", "diagnostics", "operation"}:
        tab = "overview"
    return render(request, "integracoes/claro_pbroker.html", _detail_context(request, active_tab=tab))


@login_required
@require_POST
def claro_pbroker_save(request):
    _require_any_perm(request, "configuracoes.manage_integrations", "claro_pbroker.manage_pbroker_config")
    integration = get_claro_pbroker_integration()
    form = ClaroPBrokerConfigurationForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Não foi possível salvar a configuração do Claro PBroker. Revise os campos destacados.")
        return render(
            request,
            "integracoes/claro_pbroker.html",
            _detail_context(request, active_tab="configuration", form=form),
        )
    values = dict(form.cleaned_data)
    enabled = bool(values.pop("enabled"))
    username = str(values.pop("username") or "").strip()
    new_password = values.pop("password") or ""
    encrypted = integration.secret_ciphertext
    if new_password:
        try:
            encrypted = get_secret_protector().protect(new_password)
        except IntegrationError as exc:
            form.add_error("password", exc.safe_message)
            return render(
                request,
                "integracoes/claro_pbroker.html",
                _detail_context(request, active_tab="configuration", form=form),
            )
    merged_config = {**effective_claro_pbroker_config(integration), **values}
    integration.enabled = enabled
    integration.username = username
    integration.secret_ciphertext = encrypted
    integration.config = merged_config
    integration.last_error = ""
    integration.save(update_fields=("enabled", "username", "secret_ciphertext", "config", "last_error", "updated_at"))
    AuditService.record(
        request=request,
        user=request.user,
        category="INTEGRATION",
        action="CLARO_PBROKER_CONFIG_UPDATED",
        module="Integrações",
        description="Configuração da integração Claro PBroker atualizada",
        obj=integration,
        metadata={
            "integration": integration.key,
            "enabled": integration.enabled,
            "simulation_mode": merged_config["simulation_mode"],
            "allow_real_external": merged_config["allow_real_external"],
            "operation_mode": merged_config["operation_mode"],
            "credentials_updated": bool(new_password),
        },
    )
    messages.success(request, "Configuração do Claro PBroker salva com segurança.")
    return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=configuration")


@login_required
@require_POST
def claro_pbroker_save_recipient(request):
    _require_any_perm(request, "configuracoes.manage_integrations", "claro_pbroker.manage_pbroker_config")
    form = ClaroPBrokerProjectEmailForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Revise os e-mails informados para o projeto.")
        return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=configuration")
    code = form.cleaned_data["project_code"]
    cfg_obj, _ = ClaroPBrokerEmailConfig.objects.update_or_create(
        project_code=code,
        defaults={
            "canonical_project": canonical_name_for_project_code(code),
            "recipients": form.cleaned_data["recipients"],
            "cc": form.cleaned_data["cc"],
            "active": bool(form.cleaned_data["active"]),
            "auto_send_enabled": bool(form.cleaned_data["auto_send_enabled"]),
            "updated_by": request.user,
        },
    )
    AuditService.record(
        request=request,
        user=request.user,
        category="INTEGRATION",
        action="CLARO_PBROKER_RECIPIENTS_UPDATED",
        module="Claro PBroker",
        description=f"Destinatários do projeto {cfg_obj.canonical_project} atualizados",
        obj=cfg_obj,
        metadata={
            "project_code": code,
            "recipient_count": len(cfg_obj.recipient_list()),
            "cc_count": len(cfg_obj.cc_list()),
            "active": cfg_obj.active,
            "auto_send_enabled": cfg_obj.auto_send_enabled,
        },
    )
    messages.success(request, f"Destinatários do projeto {cfg_obj.canonical_project} atualizados.")
    return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=configuration")


@login_required
@require_POST
def claro_pbroker_test(request):
    _require_any_perm(request, "configuracoes.view_integrations", "claro_pbroker.manage_pbroker_config")
    _require_any_perm(request, "configuracoes.run_integrations", "claro_pbroker.collect_pbroker_recs")
    integration = get_claro_pbroker_integration()
    run = IntegrationRun.objects.create(
        integration=integration,
        operation=IntegrationRun.Operation.TEST,
        status=IntegrationRun.Status.RUNNING,
        triggered_by=request.user,
    )
    now = timezone.now()
    try:
        with build_claro_portal_client(integration) as client:
            result = client.check_availability()
        ok = result.ok
        latency_ms = result.latency_ms
        message = result.message
        error_code = result.error_code
    except IntegrationError as exc:
        ok = False
        latency_ms = 0
        message = exc.safe_message
        error_code = exc.error_code
    except Exception as exc:
        ok = False
        latency_ms = 0
        message = f"Falha sanitizada no teste Claro PBroker ({type(exc).__name__})."
        error_code = type(exc).__name__

    finished = timezone.now()
    run.status = IntegrationRun.Status.SUCCESS if ok else IntegrationRun.Status.FAILED
    run.finished_at = finished
    run.duration_ms = latency_ms
    run.message = message[:240]
    run.save(update_fields=("status", "finished_at", "duration_ms", "message"))

    integration.last_test_at = finished
    integration.last_latency_ms = latency_ms
    if ok:
        integration.status = Integration.Status.CONNECTED
        integration.last_success_at = finished
        integration.last_error = ""
    else:
        integration.status = Integration.Status.UNAVAILABLE
        integration.last_error = message[:240]
        integration.last_error_at = finished
    integration.save(update_fields=(
        "status", "last_test_at", "last_latency_ms", "last_success_at", "last_error", "last_error_at", "updated_at",
    ))

    AuditService.record(
        request=request,
        user=request.user,
        category="INTEGRATION",
        action="CLARO_PBROKER_TESTED",
        module="Integrações",
        description="Teste de conexão Claro PBroker executado (somente leitura)",
        obj=integration,
        result="SUCCESS" if ok else "FAILED",
        metadata={"latency_ms": latency_ms, "error_code": error_code, "run_id": run.pk},
    )
    (messages.success if ok else messages.error)(request, message)
    return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=diagnostics")


@login_required
@require_POST
def claro_pbroker_toggle_pause(request):
    _require_any_perm(request, "configuracoes.manage_integrations", "claro_pbroker.manage_pbroker_config")
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    cfg["paused"] = not cfg["paused"]
    integration.config = cfg
    integration.save(update_fields=("config", "updated_at"))
    cancelled = 0
    if cfg["paused"]:
        cancelled = clear_paused_pending_jobs(actor=request.user)
    AuditService.record(
        request=request,
        user=request.user,
        category="INTEGRATION",
        action="CLARO_PBROKER_PAUSED" if cfg["paused"] else "CLARO_PBROKER_RESUMED",
        module="Claro PBroker",
        description="Novas execuções Claro PBroker interrompidas" if cfg["paused"] else "Execuções Claro PBroker retomadas",
        obj=integration,
        metadata={"paused": cfg["paused"], "cancelled_pending_jobs": cancelled},
    )
    if cfg["paused"]:
        messages.warning(request, f"Novas execuções do Claro PBroker foram interrompidas sem afetar demais serviços do ARION ({cancelled} pendente(s) cancelada(s)).")
    else:
        messages.success(request, "Execuções do Claro PBroker retomadas.")
    return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=operation")


@login_required
@require_POST
def claro_pbroker_enqueue(request):
    _require_any_perm(request, "configuracoes.run_integrations", "claro_pbroker.collect_pbroker_recs")
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    job_type = str(request.POST.get("job_type") or ClaroPBrokerJobRequest.JobType.COLLECT).strip().upper()
    if job_type not in {
        ClaroPBrokerJobRequest.JobType.COLLECT,
        ClaroPBrokerJobRequest.JobType.FULL_CYCLE,
        ClaroPBrokerJobRequest.JobType.SYNC_CLOSED,
    }:
        job_type = ClaroPBrokerJobRequest.JobType.COLLECT
    if cfg["paused"] and job_type != ClaroPBrokerJobRequest.JobType.SYNC_CLOSED:
        messages.warning(request, "Claro PBroker está pausado. Retome as execuções antes de enfileirar novos ciclos.")
        return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=operation")
    job = enqueue_job_request(job_type, requested_by=request.user)
    AuditService.record(
        request=request,
        user=request.user,
        category="INTEGRATION",
        action="CLARO_PBROKER_JOB_ENQUEUED",
        module="Claro PBroker",
        description=f"Solicitação assíncrona {job.get_job_type_display()} enfileirada",
        obj=integration,
        metadata={"job_id": job.pk, "job_type": job_type, "simulation_mode": cfg["simulation_mode"]},
    )
    messages.success(request, f"{job.get_job_type_display()} enfileirado (#{job.pk}) para execução assíncrona pelo Worker.")
    return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=operation")


@login_required
@require_POST
def claro_pbroker_remove_credentials(request):
    _require_any_perm(request, "configuracoes.manage_integrations", "claro_pbroker.manage_pbroker_config")
    if request.POST.get("confirm") != "yes":
        messages.error(request, "Confirme a remoção das credenciais.")
        return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=configuration")
    integration = get_claro_pbroker_integration()
    cfg = effective_claro_pbroker_config(integration)
    cfg["allow_real_external"] = False
    integration.username = ""
    integration.secret_ciphertext = ""
    integration.enabled = False
    integration.config = cfg
    integration.status = Integration.Status.NOT_CONFIGURED
    integration.last_error = ""
    integration.save(update_fields=(
        "username", "secret_ciphertext", "enabled", "config", "status", "last_error", "updated_at",
    ))
    AuditService.record(
        request=request,
        user=request.user,
        category="INTEGRATION",
        action="CLARO_PBROKER_CREDENTIALS_REMOVED",
        module="Integrações",
        description="Credenciais protegidas do Claro PBroker removidas",
        obj=integration,
        metadata={"integration": integration.key, "credentials_configured": False},
    )
    messages.success(request, "Credenciais do Claro PBroker removidas e operação real desabilitada.")
    return redirect(f"{redirect('configuracoes:integracoes:claro-pbroker').url}?tab=configuration")
