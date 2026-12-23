"""Persistent models for the Claro PBroker integration.

External Claro payload attributes are intentionally separated from internal
ARION OPS workflow state, retries, locks, idempotency keys, and audit logs.
"""

from django.conf import settings
from django.db import models
from django.utils import timezone


PERMISSIONS = (
    ("access_pbroker_panel", "Acessar painel operacional Claro PBroker"),
    ("view_pbroker_recs", "Visualizar RECs do Claro PBroker"),
    ("assign_pbroker_recs", "Assumir responsabilidade por RECs"),
    ("collect_pbroker_recs", "Solicitar coleta de RECs na Claro"),
    ("send_pbroker_email", "Enviar e-mails de tratativa Claro PBroker"),
    ("resend_pbroker_email", "Reenviar e-mails de tratativa Claro PBroker"),
    ("link_pbroker_ticket", "Vincular e consultar Ticket# OTRS em RECs"),
    ("register_pbroker_claro", "Registrar chamados no Portal Claro"),
    ("reprocess_pbroker_recs", "Reprocessar operações Claro PBroker"),
    ("operate_pbroker_recs", "Aprovar, classificar, vincular e reprocessar RECs"),
    ("discard_pbroker_recs", "Cancelar ou descartar RECs com justificativa auditada"),
    ("manage_pbroker_config", "Configurar destinatários, aliases e operação Claro PBroker"),
    ("view_pbroker_audit", "Consultar auditoria e histórico técnico Claro PBroker"),
    ("view_pbroker_closed_monitor", "Visualizar monitoramento de RECs encerradas na Claro"),
)


class ClaroPBrokerProject(models.TextChoices):
    CORREIOS = "CORREIOS", "Correios"
    CAIXA = "CAIXA", "Caixa Econômica"
    BB = "BB", "Banco do Brasil"
    CARREFOUR = "CARREFOUR", "Carrefour"
    DIVERSOS = "DIVERSOS", "Diversos"


class ClaroPBrokerState(models.TextChoices):
    COLLECTED = "COLLECTED", "Coletado"
    AWAITING_SEND = "AWAITING_SEND", "Aguardando envio"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION", "Aguardando confirmação"
    BLOCKED_DESIGNATION = "BLOCKED_DESIGNATION", "Designação fora do padrão"
    EMAIL_SENT = "EMAIL_SENT", "E-mail enviado"
    AWAITING_OTRS_TICKET = "AWAITING_OTRS_TICKET", "Aguardando ticket OTRS"
    TICKET_LOCATED = "TICKET_LOCATED", "Ticket localizado"
    AWAITING_CLARO_REGISTRATION = "AWAITING_CLARO_REGISTRATION", "Aguardando registro Claro"
    REGISTERING = "REGISTERING", "Registrando"
    REGISTERED = "REGISTERED", "Registrado"
    RECOVERABLE_FAILURE = "RECOVERABLE_FAILURE", "Falha recuperável"
    NEEDS_INTERVENTION = "NEEDS_INTERVENTION", "Necessita intervenção"
    DISCARDED = "DISCARDED", "Cancelado / Descartado"


AUTOMATED_RESPONSIBLE_LABEL = "ARION OPS — Automação"
LEGACY_AUTOMATION_LABELS = frozenset({
    "worker",
    "arion ops",
    "arion ops (automação)",
    "arion ops — automação",
    "arion ops - automação",
    "sistema",
})


class ClaroPBrokerOrigin(models.TextChoices):
    MANUAL = "MANUAL", "Manual"
    AUTOMATIC = "AUTOMATICA", "Automática"
    LEGACY_IMPORT = "IMPORTACAO", "Importação legada"


class ClaroPBrokerRecord(models.Model):
    """Operational REC record managed by ARION OPS."""

    class FailedStage(models.TextChoices):
        NONE = "", "Nenhuma"
        COLLECT = "collect", "Coleta"
        EMAIL = "email", "Envio de e-mail"
        OTRS = "otrs", "Localização OTRS"
        REGISTER = "register", "Registro na Claro"

    # ── Dados provenientes do Portal Claro (origem externa) ───────────────
    rec_id = models.CharField("Identificador REC", max_length=40, unique=True)
    recovery_number = models.CharField("Numeração de recuperação", max_length=40, db_index=True)
    client_raw = models.CharField("Cliente (Claro)", max_length=150, blank=True, db_index=True)
    claro_designation = models.CharField("Designação Claro", max_length=150, blank=True, db_index=True)
    operator_designation = models.CharField("BL / Designação Operadora", max_length=150, blank=True, db_index=True)
    symptom = models.TextField("Sintoma", blank=True)
    interface_status = models.CharField("Status da interface", max_length=40, blank=True)
    equipment_status = models.CharField("Status do equipamento", max_length=40, blank=True)
    operator_ticket_external = models.CharField("Chamado na operadora (Claro)", max_length=80, blank=True, db_index=True)
    portal_opened_at = models.DateTimeField("Abertura no portal Claro", null=True, blank=True, db_index=True)
    operator_registered_at = models.DateTimeField("Registro na operadora (Claro)", null=True, blank=True)
    portal_updated_at = models.DateTimeField("Atualização no portal Claro", null=True, blank=True)
    claro_payload_meta = models.JSONField("Metadados Claro (sanitizados)", default=dict, blank=True)

    # ── Normalização canônica ARION OPS (Data Scope: Operadora × Projeto) ─
    operator_name = models.CharField("Operadora", max_length=60, default="CLARO", db_index=True)
    project_code = models.CharField(
        "Código do projeto",
        max_length=24,
        choices=ClaroPBrokerProject.choices,
        default=ClaroPBrokerProject.DIVERSOS,
        db_index=True,
    )
    canonical_project = models.CharField("Projeto canônico", max_length=140, default="Diversos", db_index=True)

    # ── Estado interno do processamento ARION OPS ─────────────────────────
    state = models.CharField(
        "Estado operacional",
        max_length=32,
        choices=ClaroPBrokerState.choices,
        default=ClaroPBrokerState.COLLECTED,
        db_index=True,
    )
    failed_stage = models.CharField(
        "Etapa da falha",
        max_length=16,
        choices=FailedStage.choices,
        default=FailedStage.NONE,
        blank=True,
    )
    otrs_ticket_number = models.CharField("Ticket OTRS", max_length=40, blank=True, db_index=True)
    otrs_ticket_external_id = models.PositiveBigIntegerField("ID interno Ticket OTRS", null=True, blank=True)
    otrs_queue_name = models.CharField("Fila OTRS", max_length=200, blank=True)
    otrs_candidates = models.JSONField("Candidatos OTRS (reconciliação)", default=list, blank=True)

    collected_at = models.DateTimeField("Data de coleta", default=timezone.now, db_index=True)
    email_sent_at = models.DateTimeField("Data de envio do e-mail", null=True, blank=True, db_index=True)
    otrs_ticket_opened_at = models.DateTimeField("Abertura do ticket OTRS", null=True, blank=True, db_index=True)
    otrs_located_at = models.DateTimeField("Data de localização OTRS", null=True, blank=True)
    registered_at = models.DateTimeField("Data de registro na Claro", null=True, blank=True, db_index=True)
    discarded_at = models.DateTimeField("Data de cancelamento/descarte", null=True, blank=True)

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="claro_pbroker_records",
        verbose_name="Responsável",
    )
    origin_collect = models.CharField(
        "Origem da coleta",
        max_length=16,
        choices=ClaroPBrokerOrigin.choices,
        default=ClaroPBrokerOrigin.AUTOMATIC,
    )
    origin_send = models.CharField(
        "Origem do envio",
        max_length=16,
        choices=ClaroPBrokerOrigin.choices,
        blank=True,
        default="",
    )
    collected_by_label = models.CharField("Coletado por", max_length=150, blank=True)
    sent_by_label = models.CharField("Enviado por", max_length=150, blank=True)

    attempts = models.PositiveSmallIntegerField("Tentativas", default=0)
    next_attempt_at = models.DateTimeField("Próxima tentativa", null=True, blank=True, db_index=True)
    last_error = models.CharField("Último erro (sanitizado)", max_length=240, blank=True)
    last_error_code = models.CharField("Código técnico do erro", max_length=60, blank=True)

    email_operation_key = models.CharField(
        "Chave idempotente de e-mail",
        max_length=80,
        null=True,
        blank=True,
        unique=True,
    )
    registration_operation_key = models.CharField(
        "Chave idempotente de registro",
        max_length=80,
        null=True,
        blank=True,
        unique=True,
    )

    discard_reason = models.TextField("Justificativa de cancelamento/descarte", blank=True)
    discarded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="discarded_claro_pbroker_records",
        verbose_name="Cancelado por",
    )

    legacy_source = models.CharField("Origem legada", max_length=40, blank=True)
    legacy_id = models.PositiveIntegerField("ID legado", null=True, blank=True)
    is_historical_import = models.BooleanField("Registro histórico importado", default=False, db_index=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-portal_opened_at", "-collected_at", "-pk")
        permissions = PERMISSIONS
        indexes = [
            models.Index(fields=("state", "is_historical_import", "next_attempt_at"), name="pbroker_queue_due_idx"),
            models.Index(fields=("canonical_project", "state"), name="pbroker_proj_state_idx"),
            models.Index(fields=("operator_name", "canonical_project"), name="pbroker_scope_idx"),
        ]
        verbose_name = "REC Claro PBroker"
        verbose_name_plural = "RECs Claro PBroker"

    def __str__(self):
        return f"REC {self.rec_id} · {self.canonical_project} [{self.get_state_display()}]"

    @property
    def primary_portal_date(self):
        return (
            self.portal_opened_at
            or self.operator_registered_at
            or self.portal_updated_at
            or self.collected_at
        )

    @property
    def has_external_ticket(self):
        return bool(str(self.operator_ticket_external or "").strip())

    @property
    def has_otrs_ticket(self):
        return bool(str(self.otrs_ticket_number or "").strip())

    @property
    def is_terminal(self):
        return self.state in {ClaroPBrokerState.REGISTERED, ClaroPBrokerState.DISCARDED}

    @property
    def is_blocked_designation(self):
        return self.state == ClaroPBrokerState.BLOCKED_DESIGNATION

    @property
    def eligibility_meta(self):
        meta = self.claro_payload_meta if isinstance(self.claro_payload_meta, dict) else {}
        elig = meta.get("eligibility")
        return elig if isinstance(elig, dict) else {}

    @property
    def eligibility_reason(self):
        elig = self.eligibility_meta
        if elig.get("reason"):
            return str(elig["reason"])
        if self.is_blocked_designation and self.last_error:
            return str(self.last_error)
        return ""

    @property
    def is_automated_responsible(self):
        if self.owner_id is not None:
            return False
        sent_label = str(self.sent_by_label or "").strip().casefold()
        collected_label = str(self.collected_by_label or "").strip().casefold()
        if self.origin_send == ClaroPBrokerOrigin.AUTOMATIC or sent_label in LEGACY_AUTOMATION_LABELS:
            return True
        if self.origin_collect == ClaroPBrokerOrigin.AUTOMATIC and collected_label in LEGACY_AUTOMATION_LABELS:
            return True
        return False

    @property
    def responsible_display(self):
        if self.owner_id is not None and self.owner:
            return self.owner.get_full_name() or self.owner.get_username()
        if self.is_automated_responsible:
            return AUTOMATED_RESPONSIBLE_LABEL
        return ""

    @property
    def is_simulated(self):
        meta = self.claro_payload_meta if isinstance(self.claro_payload_meta, dict) else {}
        return (
            self.legacy_source == "simulation"
            or bool(meta.get("simulated"))
            or str(self.rec_id or "").strip().upper().startswith("SIM-")
        )

    @property
    def has_ticket_divergence(self) -> bool:
        otrs = str(self.otrs_ticket_number or "").strip()
        ext = str(self.operator_ticket_external or "").strip()
        return bool(otrs and ext and otrs != ext)

    @property
    def registration_origin_kind(self) -> str:
        """Return 'arion_confirmed', 'origin_preexisting', 'divergence', or ''."""
        if self.has_ticket_divergence:
            return "divergence"
        meta = self.claro_payload_meta if isinstance(self.claro_payload_meta, dict) else {}
        reg_meta = meta.get("registration_confirmation")
        if isinstance(reg_meta, dict):
            source = str(reg_meta.get("source") or "").strip()
            if source in {"arion_confirmed", "origin_preexisting", "divergence"}:
                return source
        if self.state == ClaroPBrokerState.REGISTERED:
            op_key = str(self.registration_operation_key or "").strip()
            otrs = str(self.otrs_ticket_number or "").strip()
            ext = str(self.operator_ticket_external or "").strip()
            if op_key and not op_key.startswith("REG-CONFIRMED-") and otrs and ext == otrs:
                return "arion_confirmed"
            if ext:
                return "origin_preexisting"
        return ""

    @property
    def registration_origin_label(self) -> str:
        kind = self.registration_origin_kind
        if kind == "arion_confirmed":
            return "Confirmado pelo ARION OPS"
        if kind == "origin_preexisting":
            return "Registrado previamente na origem"
        if kind == "divergence":
            return "Divergência OTRS × Claro"
        return ""

    @property
    def designation_history(self) -> list:
        meta = self.claro_payload_meta if isinstance(self.claro_payload_meta, dict) else {}
        history = meta.get("designation_history")
        return history if isinstance(history, list) else []


class ClaroPBrokerProjectAlias(models.Model):
    """Configurable mapping from Claro raw client names to canonical ARION OPS projects."""

    client_normalized = models.CharField("Cliente normalizado (Claro)", max_length=120, unique=True)
    project_code = models.CharField("Código do projeto", max_length=24, choices=ClaroPBrokerProject.choices)
    canonical_project = models.CharField("Projeto canônico ARION OPS", max_length=140)
    requires_confirmation = models.BooleanField("Exige confirmação humana antes do e-mail", default=False)
    active = models.BooleanField("Ativo", default=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("client_normalized",)
        verbose_name = "alias de cliente Claro PBroker"
        verbose_name_plural = "aliases de clientes Claro PBroker"

    def __str__(self):
        return f"{self.client_normalized} → {self.canonical_project}"


class ClaroPBrokerEmailConfig(models.Model):
    """Recipient routing configuration per project for Claro PBroker solicitation emails."""

    project_code = models.CharField(
        "Projeto",
        max_length=24,
        choices=ClaroPBrokerProject.choices,
        unique=True,
    )
    canonical_project = models.CharField("Projeto canônico", max_length=140)
    recipients = models.TextField("Destinatários (Para)", blank=True, help_text="Separe múltiplos e-mails por vírgula.")
    cc = models.TextField("Cópia (CC)", blank=True, help_text="Opcional. Separe múltiplos e-mails por vírgula.")
    active = models.BooleanField("Ativo", default=True)
    auto_send_enabled = models.BooleanField("Permitir envio automático neste projeto", default=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="claro_pbroker_email_configs",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("project_code",)
        verbose_name = "configuração de e-mail Claro PBroker"
        verbose_name_plural = "configurações de e-mail Claro PBroker"

    def __str__(self):
        return f"{self.canonical_project} ({self.project_code})"

    def recipient_list(self):
        return [item.strip() for item in str(self.recipients or "").split(",") if item.strip()]

    def cc_list(self):
        return [item.strip() for item in str(self.cc or "").split(",") if item.strip()]


class ClaroPBrokerEmailDispatch(models.Model):
    """Immutable ledger of every email solicitation attempt for idempotency and auditing."""

    class Status(models.TextChoices):
        SENT = "SENT", "Enviado"
        SIMULATED = "SIMULATED", "Simulado"
        FAILED = "FAILED", "Falha"
        UNCERTAIN = "UNCERTAIN", "Resultado indeterminado"
        BLOCKED = "BLOCKED", "Bloqueado"

    class ProviderMode(models.TextChoices):
        SIMULATED = "simulated", "Simulado (DEV)"
        SMTP_CUSTOM = "smtp_custom", "SMTP dedicado Claro PBroker"
        BREVO_SMTP = "brevo_smtp", "Brevo SMTP (ARION OPS)"

    record = models.ForeignKey(ClaroPBrokerRecord, on_delete=models.CASCADE, related_name="email_dispatches")
    operation_id = models.CharField("ID da operação", max_length=64, unique=True)
    subject = models.CharField("Assunto", max_length=300)
    sender_effective = models.CharField("Remetente efetivo", max_length=254, blank=True)
    recipients_effective = models.JSONField("Destinatários efetivos", default=list)
    cc_effective = models.JSONField("CC efetivos", default=list)
    provider_mode = models.CharField("Provedor", max_length=20, choices=ProviderMode.choices, default=ProviderMode.SIMULATED)
    status = models.CharField("Status", max_length=16, choices=Status.choices, db_index=True)
    error_message = models.CharField("Diagnóstico sanitizado", max_length=240, blank=True)
    origin = models.CharField("Origem", max_length=16, choices=ClaroPBrokerOrigin.choices, default=ClaroPBrokerOrigin.MANUAL)
    triggered_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="claro_pbroker_email_dispatches",
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "disparo de e-mail Claro PBroker"
        verbose_name_plural = "disparos de e-mail Claro PBroker"

    def __str__(self):
        return f"{self.operation_id} · REC {self.record.rec_id} · {self.status}"


class ClaroPBrokerEvent(models.Model):
    """Append-only operational event log for each REC."""

    record = models.ForeignKey(ClaroPBrokerRecord, on_delete=models.CASCADE, related_name="events")
    previous_state = models.CharField("Estado anterior", max_length=32, blank=True)
    new_state = models.CharField("Novo estado", max_length=32, blank=True)
    action = models.CharField("Ação", max_length=64, db_index=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="claro_pbroker_events",
    )
    actor_label = models.CharField("Executor", max_length=150, blank=True)
    justification = models.TextField("Justificativa / detalhe", blank=True)
    metadata = models.JSONField("Metadados sanitizados", default=dict, blank=True)
    run = models.ForeignKey(
        "integracoes.IntegrationRun",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="claro_pbroker_events",
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        indexes = [models.Index(fields=("record", "created_at"), name="pbroker_event_rec_at_idx")]
        verbose_name = "evento Claro PBroker"
        verbose_name_plural = "eventos Claro PBroker"

    def __str__(self):
        return f"REC {self.record.rec_id} · {self.action}"


class ClaroPBrokerJobRequest(models.Model):
    """Persistent asynchronous queue consumed by integration_worker (never blocks HTTP)."""

    class JobType(models.TextChoices):
        FULL_CYCLE = "FULL_CYCLE", "Ciclo completo Claro PBroker"
        COLLECT = "COLLECT", "Coleta manual de RECs"
        REPROCESS_RECORD = "REPROCESS_RECORD", "Reprocessamento controlado de REC"
        SYNC_CLOSED = "SYNC_CLOSED", "Sincronização de RECs encerradas na Claro"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pendente"
        RUNNING = "RUNNING", "Em execução"
        COMPLETED = "COMPLETED", "Concluído"
        FAILED = "FAILED", "Falha"
        CANCELLED = "CANCELLED", "Cancelado"

    job_type = models.CharField("Tipo de operação", max_length=24, choices=JobType.choices, db_index=True)
    status = models.CharField("Status", max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    target_record = models.ForeignKey(
        ClaroPBrokerRecord,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="job_requests",
    )
    payload = models.JSONField("Parâmetros", default=dict, blank=True)
    result_summary = models.JSONField("Resumo do resultado", default=dict, blank=True)
    error_message = models.CharField("Erro sanitizado", max_length=240, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="claro_pbroker_job_requests",
    )
    run = models.ForeignKey(
        "integracoes.IntegrationRun",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="claro_pbroker_jobs",
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        indexes = [models.Index(fields=("status", "created_at"), name="pbroker_job_status_idx")]
        verbose_name = "solicitação de execução Claro PBroker"
        verbose_name_plural = "solicitações de execução Claro PBroker"

    def __str__(self):
        return f"{self.get_job_type_display()} · {self.get_status_display()}"


class ClaroPBrokerClosedRecord(models.Model):
    """Espelho local somente-leitura das RECs encerradas no Portal Claro PBroker.

    Armazena exclusivamente dados operacionais necessários à correlação com o
    OTRS e à exibição no módulo Chamados. Nunca persiste a senha de encerramento
    fornecida pelo Portal Claro.
    """

    class CorrelationStatus(models.TextChoices):
        OPEN_IN_OTRS = "OPEN_IN_OTRS", "Encerrada na Claro · OTRS aberto"
        CLOSED_IN_OTRS = "CLOSED_IN_OTRS", "Encerrada na Claro e OTRS"
        NO_OTRS_TICKET = "NO_OTRS_TICKET", "Sem chamado OTRS correspondente"
        NEEDS_REVIEW = "NEEDS_REVIEW", "Divergência / revisão necessária"
        REOPENED_IN_CLARO = "REOPENED_IN_CLARO", "Reaberta na Claro"

    rec_id = models.CharField("REC (num_recup)", max_length=64, unique=True)
    operator_ticket_number = models.CharField("Chamado operadora (OTRS)", max_length=80, blank=True, db_index=True)
    client_raw = models.CharField("Cliente (origem Claro)", max_length=200, blank=True)
    operator_name = models.CharField("Operadora", max_length=120, blank=True)
    project_code = models.CharField(
        "Projeto canônico",
        max_length=24,
        choices=ClaroPBrokerProject.choices,
        default=ClaroPBrokerProject.DIVERSOS,
        db_index=True,
    )
    canonical_project = models.CharField("Nome do projeto", max_length=120, blank=True)
    claro_designation = models.CharField("Designação Claro", max_length=160, blank=True)
    operator_designation = models.CharField("Designação operadora (BL)", max_length=160, blank=True, db_index=True)
    acesso_lp_claro = models.CharField("Acesso LP Claro", max_length=120, blank=True)

    portal_status = models.CharField("Status Claro", max_length=16, default="F", db_index=True)
    ticket_reaberto = models.BooleanField("Ticket reaberto na Claro", default=False, db_index=True)
    portal_opened_at = models.DateTimeField("Abertura na Claro (UTC)", null=True, blank=True)
    portal_closed_at = models.DateTimeField("Encerramento na Claro (UTC)", null=True, blank=True, db_index=True)

    fato = models.CharField("Fato", max_length=240, blank=True)
    causa = models.CharField("Causa", max_length=240, blank=True)
    acao = models.CharField("Ação", max_length=240, blank=True)

    correlation_status = models.CharField(
        "Estado da correlação",
        max_length=32,
        choices=CorrelationStatus.choices,
        default=CorrelationStatus.NO_OTRS_TICKET,
        db_index=True,
    )
    otrs_ticket_external_id = models.PositiveBigIntegerField("TicketID OTRS", null=True, blank=True, db_index=True)
    otrs_ticket_number = models.CharField("Ticket# OTRS correlacionado", max_length=80, blank=True, db_index=True)
    otrs_queue_name = models.CharField("Fila OTRS", max_length=200, blank=True)
    otrs_business_status = models.CharField("Status operacional OTRS", max_length=24, blank=True)
    correlation_note = models.CharField("Observação da correlação", max_length=240, blank=True)

    closure_cycle = models.PositiveIntegerField("Ciclo de encerramento", default=1)
    first_detected_at = models.DateTimeField("Primeira detecção", default=timezone.now)
    pending_since = models.DateTimeField("Pendente no OTRS desde", null=True, blank=True)
    resolved_at = models.DateTimeField("Pendência resolvida em", null=True, blank=True)
    reopened_confirmed_at = models.DateTimeField("Reabertura confirmada em", null=True, blank=True)
    last_synced_at = models.DateTimeField("Última sincronização", default=timezone.now, db_index=True)
    history = models.JSONField("Histórico de alterações e reaberturas", default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("-portal_closed_at", "-last_synced_at", "-pk")
        indexes = [
            models.Index(fields=("correlation_status", "portal_closed_at"), name="pbroker_closed_corr_at_idx"),
            models.Index(fields=("otrs_ticket_external_id", "correlation_status"), name="pbroker_closed_otrs_corr_idx"),
            models.Index(fields=("portal_status", "ticket_reaberto"), name="pbroker_closed_origin_idx"),
        ]
        verbose_name = "REC encerrada na Claro"
        verbose_name_plural = "RECs encerradas na Claro"

    def __str__(self):
        return f"REC {self.rec_id} · {self.operator_ticket_number or 'sem OTRS'} · {self.correlation_status}"

    @property
    def is_confirmed_closed_in_claro(self) -> bool:
        return str(self.portal_status or "").strip().upper() == "F" and not self.ticket_reaberto

    @property
    def closure_reason_summary(self) -> str:
        parts = [p for p in (self.causa, self.fato, self.acao) if str(p or "").strip()]
        if not parts:
            return "Não informado pela Claro"
        # Preserve concise single-line summary starting with Causa when available.
        return " · ".join(dict.fromkeys(str(p).strip() for p in parts))[:240]


class ClaroPBrokerClosedAlert(models.Model):
    """Alerta operacional interno deduplicado para REC encerrada na Claro com OTRS aberto."""

    class Status(models.TextChoices):
        ACTIVE = "ACTIVE", "Ativo"
        RESOLVED_OTRS_CLOSED = "RESOLVED_OTRS_CLOSED", "Resolvido (OTRS encerrado)"
        RESOLVED_CLARO_REOPENED = "RESOLVED_CLARO_REOPENED", "Atualizado (REC reaberta na Claro)"

    closed_record = models.ForeignKey(
        ClaroPBrokerClosedRecord,
        on_delete=models.CASCADE,
        related_name="alerts",
    )
    closure_cycle = models.PositiveIntegerField("Ciclo de encerramento", default=1)
    otrs_ticket_external_id = models.PositiveBigIntegerField("TicketID OTRS", db_index=True)
    otrs_ticket_number = models.CharField("Ticket# OTRS", max_length=80, db_index=True)
    title = models.CharField("Título", max_length=180)
    message = models.CharField("Mensagem", max_length=400)
    status = models.CharField(
        "Status",
        max_length=32,
        choices=Status.choices,
        default=Status.ACTIVE,
        db_index=True,
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        constraints = [
            models.UniqueConstraint(
                fields=("closed_record", "closure_cycle"),
                name="uniq_pbroker_closed_alert_cycle",
            ),
        ]
        indexes = [
            models.Index(fields=("status", "created_at"), name="pbroker_closed_alert_st_idx"),
            models.Index(fields=("otrs_ticket_external_id", "status"), name="pbroker_closed_alert_tkt_idx"),
        ]
        verbose_name = "alerta operacional de encerramento Claro"
        verbose_name_plural = "alertas operacionais de encerramento Claro"

    def __str__(self):
        return f"Alerta REC {self.closed_record.rec_id} · OTRS {self.otrs_ticket_number} ({self.status})"


class ClaroPBrokerClosedAlertRead(models.Model):
    """Registra leitura/ciência individual de um alerta sem remover a pendência da aba."""

    alert = models.ForeignKey(
        ClaroPBrokerClosedAlert,
        on_delete=models.CASCADE,
        related_name="reads",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="claro_pbroker_closed_alert_reads",
    )
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("alert", "user"),
                name="uniq_pbroker_closed_alert_read_user",
            ),
        ]
        verbose_name = "leitura de alerta de encerramento Claro"
        verbose_name_plural = "leituras de alertas de encerramento Claro"

    def __str__(self):
        return f"Alerta #{self.alert_id} lido por {self.user}"
