from django.conf import settings
from django.db import models
from django.utils import timezone


class Integration(models.Model):
    class Key(models.TextChoices):
        CMDB = "cmdb", "CMDB ServiceUp"
        OTRS = "otrs", "OTRS MySQL"
        CLARO_PBROKER = "claro_pbroker", "Claro PBroker"

    class Status(models.TextChoices):
        NOT_CONFIGURED = "not_configured", "Não configurado"
        CONNECTED = "connected", "Conectado"
        UNAVAILABLE = "unavailable", "Indisponível"
        ATTENTION = "attention", "Atenção"

    key = models.CharField(max_length=20, choices=Key.choices, unique=True)
    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=80)
    enabled = models.BooleanField(default=False)
    status = models.CharField(max_length=24, choices=Status.choices, default=Status.NOT_CONFIGURED)
    # This JSON is written only by typed, validated forms. Passwords are never stored here.
    config = models.JSONField(default=dict, blank=True)
    accessible_databases = models.JSONField(default=list, blank=True)
    username = models.CharField(max_length=255, blank=True)
    secret_ciphertext = models.TextField(blank=True, editable=False)
    last_test_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_read_at = models.DateTimeField(null=True, blank=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    last_latency_ms = models.PositiveIntegerField(null=True, blank=True)
    last_error = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("key",)
        verbose_name = "integração"
        verbose_name_plural = "integrações"

    def __str__(self):
        return self.get_key_display()

    @property
    def credentials_configured(self):
        return bool(self.username and self.secret_ciphertext)

    @property
    def connection_status_display(self):
        if self.status == self.Status.CONNECTED:
            return "Disponível"
        return self.get_status_display()


class IntegrationRun(models.Model):
    class Operation(models.TextChoices):
        TEST = "test", "Teste de conexão"
        INSPECTION = "inspection", "Inspeção"
        READ = "read", "Leitura"
        SYNC = "sync", "Sincronização"
        COMPARE = "compare", "Comparação"
        CMDB_SYNC = "CMDB_SYNC", "Sincronização CMDB"
        OTRS_SYNC = "OTRS_SYNC", "Sincronização OTRS"
        OTRS_FAST_SYNC = "OTRS_FAST_SYNC", "Sincronização rápida OTRS"
        OTRS_FULL_SYNC = "OTRS_FULL_SYNC", "Reconciliação completa OTRS"
        OTRS_RELATION_SYNC = "OTRS_RELATION_SYNC", "Relações OTRS"
        RECONCILE = "RECONCILE", "Reconciliação"
        CLARO_COLLECT = "CLARO_COLLECT", "Coleta Claro PBroker"
        CLARO_REGISTER = "CLARO_REGISTER", "Registro Claro PBroker"
        CLARO_CYCLE = "CLARO_CYCLE", "Ciclo Claro PBroker"
        CLARO_CLOSED = "CLARO_CLOSED", "Monitoramento de encerradas Claro"

    class Status(models.TextChoices):
        PENDING = "pending", "Pendente"
        RUNNING = "running", "Em execução"
        SUCCESS = "success", "Sucesso"
        PARTIAL = "partial", "Parcial"
        FAILED = "failed", "Falha"

    integration = models.ForeignKey(Integration, on_delete=models.CASCADE, related_name="runs")
    operation = models.CharField(max_length=20, choices=Operation.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    started_at = models.DateTimeField(auto_now_add=True, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    duration_ms = models.PositiveIntegerField(null=True, blank=True)
    records_found = models.PositiveIntegerField(null=True, blank=True)
    records_processed = models.PositiveIntegerField(default=0)
    records_created = models.PositiveIntegerField(default=0)
    records_updated = models.PositiveIntegerField(default=0)
    records_unchanged = models.PositiveIntegerField(default=0)
    records_stale = models.PositiveIntegerField(default=0)
    records_failed = models.PositiveIntegerField(default=0)
    progress_total = models.PositiveIntegerField(null=True, blank=True)
    message = models.CharField(max_length=240, blank=True)
    request_id = models.CharField(max_length=80, blank=True, db_index=True)
    triggered_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="integration_runs")

    class Meta:
        ordering = ("-started_at", "-pk")
        verbose_name = "execução de integração"
        verbose_name_plural = "execuções de integração"

    def __str__(self):
        return f"{self.integration} · {self.get_operation_display()} · {self.get_status_display()}"


class IntegrationSyncState(models.Model):
    key = models.CharField(max_length=32, unique=True)
    last_started_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_error_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=240, blank=True)
    failure_count = models.PositiveSmallIntegerField(default=0)
    last_duration_ms = models.PositiveIntegerField(null=True, blank=True)
    records_count = models.PositiveIntegerField(null=True, blank=True)
    change_cursor = models.DateTimeField(null=True, blank=True)
    last_full_success_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("key",)


class IntegrationLease(models.Model):
    key = models.CharField(max_length=32, unique=True)
    owner_token = models.CharField(max_length=64, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        ordering = ("key",)


class ExternalAPIIntegration(models.Model):
    """Credentials and health state for fixed, application-managed APIs."""

    class Provider(models.TextChoices):
        BREVO = "brevo", "Brevo"
        MAPBOX = "mapbox", "Mapbox"
        IBGE = "ibge", "IBGE — Regiões e Estados"
        OPEN_METEO = "open_meteo", "Open-Meteo — Clima e Histórico"

    class Health(models.TextChoices):
        NOT_TESTED = "not_tested", "Ainda não testada"
        AVAILABLE = "available", "Disponível"
        ERROR = "error", "Erro"

    provider = models.CharField(max_length=20, choices=Provider.choices, unique=True)
    name = models.CharField(max_length=100)
    enabled = models.BooleanField(default=False)
    # Only non-secret, validated settings belong here. Private API keys are encrypted below.
    config = models.JSONField(default=dict, blank=True)
    secret_ciphertext = models.TextField(blank=True, editable=False)
    smtp_secret_ciphertext = models.TextField(blank=True, editable=False)
    allow_real_sends = models.BooleanField(default=False)
    health = models.CharField(max_length=20, choices=Health.choices, default=Health.NOT_TESTED)
    last_test_at = models.DateTimeField(null=True, blank=True)
    last_success_at = models.DateTimeField(null=True, blank=True)
    last_latency_ms = models.PositiveIntegerField(null=True, blank=True)
    last_error = models.CharField(max_length=240, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("provider",)
        verbose_name = "integração de API externa"
        verbose_name_plural = "integrações de APIs externas"

    @property
    def credential_configured(self):
        if self.provider == self.Provider.IBGE:
            return True
        if self.provider == self.Provider.OPEN_METEO:
            from .services.geo_configuration import weather_configuration
            from .clients.public_data import PublicDataError
            try:
                cfg = weather_configuration(self)
                return bool(self.secret_ciphertext) if cfg["mode"] == "commercial" else True
            except PublicDataError:
                return False
        if self.provider == self.Provider.BREVO:
            return bool(self.secret_ciphertext or self.smtp_secret_ciphertext)
        return bool((self.config or {}).get("public_token"))

    @property
    def status_display(self):
        if not self.credential_configured:
            return "Não configurada"
        if self.health == self.Health.ERROR:
            return "Erro"
        if self.health == self.Health.AVAILABLE:
            return "Disponível"
        return "Configurada"

    def __str__(self):
        return self.name


class ExternalAPIHealthCheck(models.Model):
    class Status(models.TextChoices):
        SUCCESS = "success", "Sucesso"
        ERROR = "error", "Erro"

    integration = models.ForeignKey(ExternalAPIIntegration, on_delete=models.CASCADE, related_name="checks")
    method = models.CharField(max_length=16, blank=True, choices=(("smtp", "SMTP Relay"), ("api_rest", "API REST"), ("mapbox", "Mapbox")))
    status = models.CharField(max_length=12, choices=Status.choices)
    message = models.CharField(max_length=240)
    latency_ms = models.PositiveIntegerField(null=True, blank=True)
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "teste de saúde de API externa"
        verbose_name_plural = "testes de saúde de APIs externas"


class GeographyCatalog(models.Model):
    """Last complete validated catalog; map opening never calls IBGE."""
    key = models.CharField(max_length=20, unique=True, default="brazil")
    regions = models.JSONField(default=list)
    states = models.JSONField(default=list)
    source = models.CharField(max_length=30, default="ibge")
    synced_at = models.DateTimeField()


class WeatherHistoryFields(models.Model):
    history_checked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    consolidated_at = models.DateTimeField(null=True, blank=True, db_index=True)
    history_complete = models.BooleanField(default=False)
    revision = models.PositiveIntegerField(default=1)
    content_digest = models.CharField(max_length=64, blank=True)
    stored_bytes = models.PositiveBigIntegerField(default=0)

    class Meta:
        abstract = True


class WeatherMonth(WeatherHistoryFields):
    uf = models.CharField(max_length=2)
    region = models.CharField(max_length=2)
    period = models.DateField()
    source = models.CharField(max_length=30, default="open_meteo")
    model = models.CharField(max_length=30, default="era5")
    method = models.CharField(max_length=40, default="area-grid-v1")
    # Requested coordinates, returned cells, daily variable/value/unit and area weights.
    samples = models.JSONField(default=list)
    summary = models.JSONField(default=dict)
    completeness = models.FloatField(default=0)
    collected_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("uf", "period", "source", "model", "method"), name="weather_uf_month_source_unique")]
        indexes = [models.Index(fields=("period", "uf"), name="weather_period_uf_idx")]


class WeatherCollectionJob(models.Model):
    """Idempotent, bounded on-demand queue consumed by the existing worker."""
    uf = models.CharField(max_length=2)
    period = models.DateField()
    status = models.CharField(max_length=12, default="pending", choices=(("pending", "Pendente"), ("running", "Coletando"), ("success", "Concluído"), ("error", "Falhou"), ("paused", "Pausado"), ("cancelled", "Cancelado")))
    progress = models.JSONField(default=dict, blank=True)
    refresh_request = models.JSONField(default=dict, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_error = models.CharField(max_length=240, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("uf", "period"), name="weather_job_uf_month_unique")]
        indexes = [models.Index(fields=("status", "next_attempt_at"), name="weather_job_due_idx")]


class WeatherLocalCache(WeatherHistoryFields):
    """Shared municipal/model-cell cache and progressive task, never a CMDB coordinate."""
    location_key = models.CharField(max_length=220)
    city = models.CharField(max_length=200)
    uf = models.CharField(max_length=2)
    ibge_code = models.CharField(max_length=7, blank=True)
    latitude = models.FloatField(null=True)
    longitude = models.FloatField(null=True)
    precision = models.CharField(max_length=40, default="municipal_estimate")
    period = models.DateField()
    source = models.CharField(max_length=30)
    model = models.CharField(max_length=30, default="era5")
    status = models.CharField(max_length=12, default="pending", db_index=True)
    payload = models.JSONField(default=dict, blank=True)
    method = models.CharField(max_length=40, default="municipal-point-v1")
    refresh_request = models.JSONField(default=dict, blank=True)
    progress = models.JSONField(default=dict, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now)
    last_error = models.CharField(max_length=240, blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    collected_at = models.DateTimeField(null=True)
    expires_at = models.DateTimeField(null=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("location_key", "period", "source", "model"), name="weather_local_period_unique")]
        indexes = [models.Index(fields=("uf", "period", "source", "model"), name="weather_local_uf_period_idx")]


class CMDBOperatorMirror(models.Model):
    source_config_item_id = models.CharField(max_length=40, unique=True)
    source_number = models.CharField(max_length=40, unique=True, null=True, blank=True)
    name = models.CharField(max_length=300)
    category = models.CharField(max_length=160, blank=True)
    cnpj = models.CharField(max_length=80, blank=True)
    business_hours = models.CharField(max_length=300, blank=True)
    phone = models.CharField(max_length=300, blank=True)
    whatsapp = models.CharField(max_length=300, blank=True)
    opening_email = models.CharField(max_length=300, blank=True)
    followup_email = models.CharField(max_length=300, blank=True)
    portal_url = models.CharField(max_length=500, blank=True)
    escalation_1 = models.CharField(max_length=500, blank=True)
    escalation_2 = models.CharField(max_length=500, blank=True)
    escalation_3 = models.CharField(max_length=500, blank=True)
    escalation_4 = models.CharField(max_length=500, blank=True)
    escalation_5 = models.CharField(max_length=500, blank=True)
    deployment_state = models.CharField(max_length=160, blank=True)
    deployment_state_type = models.CharField(max_length=100, blank=True)
    incident_state = models.CharField(max_length=160, blank=True)
    incident_state_type = models.CharField(max_length=100, blank=True)
    definition_id = models.CharField(max_length=40, blank=True)
    version_id = models.CharField(max_length=40, blank=True)
    last_version_id = models.CharField(max_length=40, blank=True)
    source_created_at = models.DateTimeField(null=True, blank=True)
    source_last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    source_synced_at = models.DateTimeField(null=True, blank=True)
    is_present_in_source = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ("name", "source_config_item_id")
        indexes = [models.Index(fields=("name", "is_present_in_source"), name="opmirror_name_present_idx")]
        verbose_name = "espelho de operadora CMDB"
        verbose_name_plural = "espelhos de operadoras CMDB"

    def __str__(self):
        return self.name or self.source_config_item_id


class CMDBLinkMirror(models.Model):
    class OperatorResolution(models.TextChoices):
        CONFIG_ITEM_ID = "CONFIG_ITEM_ID", "ConfigItemID"
        NAME = "NAME", "Nome exato"
        UNRESOLVED = "UNRESOLVED", "Não resolvido"
        EMPTY = "EMPTY", "Vazio"

    class ProjectSource(models.TextChoices):
        LEGACY_XLSX = "LEGACY_XLSX", "Base XLSX legada"

    class LegacyOperator(models.TextChoices):
        VIVO = "VIVO", "VIVO"
        CLARO = "CLARO", "CLARO"
        ALGAR = "ALGAR", "ALGAR"

    source_config_item_id = models.CharField(max_length=40, unique=True)
    source_number = models.CharField(max_length=40, unique=True, null=True, blank=True)
    name = models.CharField(max_length=500, blank=True)
    contracting_client_raw = models.CharField(max_length=300, blank=True, db_index=True)
    contracting_client = models.CharField(max_length=300, blank=True, db_index=True)
    business_project = models.CharField(max_length=300, blank=True, db_index=True)
    business_account = models.CharField(max_length=300, blank=True)
    business_id = models.CharField(max_length=80, blank=True)
    business_identity_confidence = models.CharField(max_length=16, blank=True, default="UNCLASSIFIED")
    business_identity_source = models.CharField(max_length=32, blank=True, default="CMDB_NAME_ORIGINAL")
    city = models.CharField(max_length=200, blank=True)
    state = models.CharField(max_length=100, blank=True)
    address = models.CharField(max_length=500, blank=True)
    circuit = models.CharField(max_length=300, blank=True)
    designation = models.CharField(max_length=300, blank=True)
    operator_designation = models.CharField(max_length=300, blank=True)
    identification = models.CharField(max_length=300, blank=True)
    link_type = models.CharField(max_length=160, blank=True)
    speed_raw = models.CharField(max_length=160, blank=True)
    ip_range = models.CharField(max_length=300, blank=True)
    equipment = models.CharField(max_length=300, blank=True)
    mac_address = models.CharField(max_length=160, blank=True)
    cnpj = models.CharField(max_length=100, blank=True)
    operator_cnpj = models.CharField(max_length=100, blank=True)
    contract_number = models.CharField(max_length=200, blank=True)
    business_hours = models.CharField(max_length=300, blank=True)
    isp_notes = models.TextField(blank=True)
    customer_id = models.CharField(max_length=200, blank=True)
    isp_raw = models.CharField(max_length=300, blank=True)
    operator = models.ForeignKey(CMDBOperatorMirror, null=True, blank=True, on_delete=models.SET_NULL, related_name="links")
    operator_resolution_method = models.CharField(max_length=20, choices=OperatorResolution.choices, default=OperatorResolution.EMPTY, db_index=True)
    legacy_project = models.CharField(max_length=300, blank=True)
    project_source = models.CharField(max_length=20, choices=ProjectSource.choices, blank=True)
    legacy_operator_classification = models.CharField(max_length=16, choices=LegacyOperator.choices, blank=True)
    deployment_state = models.CharField(max_length=160, blank=True, db_index=True)
    deployment_state_type = models.CharField(max_length=100, blank=True)
    incident_state = models.CharField(max_length=160, blank=True, db_index=True)
    incident_state_type = models.CharField(max_length=100, blank=True)
    definition_id = models.CharField(max_length=40, blank=True)
    version_id = models.CharField(max_length=40, blank=True)
    last_version_id = models.CharField(max_length=40, blank=True)
    source_created_at = models.DateTimeField(null=True, blank=True)
    source_last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    source_synced_at = models.DateTimeField(null=True, blank=True)
    is_present_in_source = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ("source_number", "source_config_item_id")
        indexes = [
            models.Index(fields=("operator", "is_present_in_source"), name="linkmirror_operator_idx"),
            models.Index(fields=("state", "city"), name="linkmirror_state_city_idx"),
            models.Index(fields=("legacy_project", "is_present_in_source"), name="linkmirror_project_idx"),
        ]
        verbose_name = "espelho de link CMDB"
        verbose_name_plural = "espelhos de links CMDB"

    def __str__(self):
        return self.name or self.source_number or self.source_config_item_id


class OTRSStateMapping(models.Model):
    class BusinessStatus(models.TextChoices):
        OPEN = "OPEN", "Aberto"
        PENDING = "PENDING", "Pendente"
        SCHEDULED = "SCHEDULED", "Agendado"
        RESOLVED = "RESOLVED", "Resolvido"
        CLOSED = "CLOSED", "Fechado"
        CANCELED = "CANCELED", "Cancelado"
        UNKNOWN = "UNKNOWN", "Desconhecido"

    external_state_id = models.PositiveIntegerField(unique=True)
    external_name = models.CharField(max_length=250)
    external_type = models.CharField(max_length=120, blank=True)
    business_status = models.CharField(max_length=16, choices=BusinessStatus.choices, default=BusinessStatus.UNKNOWN, db_index=True)
    is_configured = models.BooleanField(default=False, db_index=True)
    source_last_seen_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("external_name", "external_state_id")
        verbose_name = "mapeamento de estado OTRS"
        verbose_name_plural = "mapeamentos de estados OTRS"

    def __str__(self):
        return f"{self.external_name} → {self.business_status}"


class OTRSBacklogHistory(models.Model):
    """Coverage of the last atomic, read-only NOC history reconstruction."""

    queue_name = models.CharField(max_length=250, unique=True)
    earliest_at = models.DateTimeField()
    through = models.DateTimeField()
    ticket_count = models.PositiveIntegerField(default=0)
    event_count = models.PositiveIntegerField(default=0)
    diagnostics = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)


class OTRSBacklogInterval(models.Model):
    """Proven active membership or an explicitly unknown lifecycle interval."""

    coverage = models.ForeignKey(OTRSBacklogHistory, on_delete=models.CASCADE, related_name="intervals")
    ticket_external_id = models.PositiveBigIntegerField(db_index=True)
    source_event_id = models.PositiveBigIntegerField(default=0)
    source_created_at = models.DateTimeField()
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField()
    known = models.BooleanField(default=True)
    business_status = models.CharField(max_length=16, blank=True)
    external_state_name = models.CharField(max_length=250, blank=True)
    queue_name = models.CharField(max_length=250, blank=True)
    responsibility = models.CharField(max_length=20, blank=True)

    class Meta:
        indexes = [models.Index(fields=("coverage", "started_at", "ended_at"), name="otrs_backlog_interval_idx")]
        constraints = [models.UniqueConstraint(
            fields=("coverage", "ticket_external_id", "source_event_id", "started_at"),
            name="uniq_otrs_backlog_interval",
        )]


class OTRSTicket(models.Model):
    external_id = models.PositiveBigIntegerField(unique=True)
    ticket_number = models.CharField(max_length=80, unique=True)
    title = models.CharField(max_length=500, blank=True)
    queue_external_id = models.PositiveIntegerField(db_index=True)
    queue_name = models.CharField(max_length=250)
    has_support_history = models.BooleanField(default=False, db_index=True)
    external_state_id = models.PositiveIntegerField(db_index=True)
    external_state_name = models.CharField(max_length=250)
    external_state_type = models.CharField(max_length=120, blank=True)
    business_status = models.CharField(max_length=16, choices=OTRSStateMapping.BusinessStatus.choices, default=OTRSStateMapping.BusinessStatus.UNKNOWN, db_index=True)
    is_business_open = models.BooleanField(default=False, db_index=True)
    external_priority_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    priority_name = models.CharField(max_length=160, blank=True)
    external_type_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    type_name = models.CharField(max_length=160, blank=True)
    external_service_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    service_name = models.CharField(max_length=250, blank=True)
    external_sla_id = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    sla_name = models.CharField(max_length=250, blank=True)
    responsible_user_id = models.PositiveIntegerField(null=True, blank=True)
    customer_id = models.CharField(max_length=250, blank=True)
    timeout = models.PositiveBigIntegerField(null=True, blank=True)
    until_time = models.BigIntegerField(null=True, blank=True)
    escalation_time = models.BigIntegerField(null=True, blank=True)
    escalation_update_time = models.BigIntegerField(null=True, blank=True)
    escalation_response_time = models.BigIntegerField(null=True, blank=True)
    escalation_solution_time = models.BigIntegerField(null=True, blank=True)
    source_created_at = models.DateTimeField(null=True, blank=True, db_index=True)
    source_changed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    closing_code_raw = models.CharField(max_length=250, blank=True, db_index=True)
    responsibility_raw = models.CharField(max_length=120, blank=True, db_index=True)
    responsibility_normalized = models.CharField(max_length=20, default="INDETERMINADO", db_index=True)
    resolved_at = models.DateTimeField(null=True, blank=True, db_index=True)
    terminal_state_at = models.DateTimeField(null=True, blank=True, db_index=True)
    canceled_at = models.DateTimeField(null=True, blank=True, db_index=True)
    source_last_seen_at = models.DateTimeField(null=True, blank=True, db_index=True)
    source_synced_at = models.DateTimeField(null=True, blank=True)
    is_present_in_queue = models.BooleanField(default=True, db_index=True)

    class Meta:
        ordering = ("-source_created_at", "-external_id")
        indexes = [
            models.Index(fields=("queue_external_id", "is_present_in_queue"), name="otrsticket_queue_present_idx"),
            models.Index(fields=("business_status", "source_created_at"), name="otrsticket_status_date_idx"),
        ]
        verbose_name = "ticket espelhado OTRS"
        verbose_name_plural = "tickets espelhados OTRS"

    def __str__(self):
        return self.ticket_number

    @property
    def operational_status_label(self):
        from aplicativos.integracoes.services.otrs_status import business_status_label

        return business_status_label(self.business_status)


class OTRSTicketEvent(models.Model):
    """Official lifecycle evidence; never stores article text or history payloads."""

    external_id = models.PositiveBigIntegerField(unique=True)
    ticket = models.ForeignKey(OTRSTicket, on_delete=models.CASCADE, related_name="queue_events")
    event_type = models.CharField(max_length=32)
    occurred_at = models.DateTimeField(db_index=True)
    queue_external_id = models.PositiveIntegerField()
    queue_name = models.CharField(max_length=250)
    external_state_id = models.PositiveIntegerField()
    external_state_name = models.CharField(max_length=250)
    business_status = models.CharField(max_length=16)

    class Meta:
        indexes = [models.Index(fields=("ticket", "occurred_at"), name="otrs_event_ticket_at_idx")]
        ordering = ("occurred_at", "external_id")


class OTRSQueueBackfill(models.Model):
    """Resumable keyset cursor; advanced atomically with each imported batch."""

    queue_external_id = models.PositiveIntegerField(unique=True)
    queue_name = models.CharField(max_length=250)
    last_ticket_id = models.PositiveBigIntegerField(default=0)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)


class OTRSTicketConfigItem(models.Model):
    ticket = models.ForeignKey(OTRSTicket, on_delete=models.CASCADE, related_name="config_items")
    config_item_id = models.CharField(max_length=40, db_index=True)
    cmdb_link = models.ForeignKey(CMDBLinkMirror, null=True, blank=True, on_delete=models.SET_NULL, related_name="ticket_relations")
    relation_type = models.CharField(max_length=100, db_index=True)
    relation_state = models.CharField(max_length=100, db_index=True)
    source_created_at = models.DateTimeField(null=True, blank=True)
    source_last_seen_at = models.DateTimeField(null=True, blank=True)
    source_synced_at = models.DateTimeField(null=True, blank=True)
    is_present_in_source = models.BooleanField(default=True, db_index=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("ticket", "config_item_id", "relation_type"), name="uniq_ticket_ci_relation_type")]
        indexes = [
            models.Index(fields=("ticket", "is_present_in_source"), name="ticketci_ticket_seen_idx"),
            models.Index(fields=("cmdb_link", "is_present_in_source"), name="ticketci_link_seen_idx"),
        ]
        verbose_name = "relação OTRS Ticket–ConfigItem"
        verbose_name_plural = "relações OTRS Ticket–ConfigItem"


class OTRSOperationalSnapshot(models.Model):
    """One immutable daily observation from a successful full queue sync."""

    scope_signature = models.CharField(max_length=512)
    snapshot_date = models.DateField(db_index=True)
    captured_at = models.DateTimeField(db_index=True)
    source_run = models.OneToOneField(
        IntegrationRun, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="operational_snapshot",
    )
    ticket_count = models.PositiveIntegerField(default=0)
    backlog_count = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("scope_signature", "snapshot_date"),
            name="uniq_otrs_oper_snapshot_day",
        )]
        indexes = [models.Index(fields=("scope_signature", "captured_at"), name="otrs_ops_snap_scope_at_idx")]
        ordering = ("captured_at", "pk")
        verbose_name = "snapshot operacional OTRS"
        verbose_name_plural = "snapshots operacionais OTRS"


class OTRSOperationalTicketSnapshot(models.Model):
    snapshot = models.ForeignKey(
        OTRSOperationalSnapshot, on_delete=models.CASCADE, related_name="tickets",
    )
    external_id = models.PositiveBigIntegerField()
    ticket_number = models.CharField(max_length=80)
    queue_name = models.CharField(max_length=250)
    external_state_name = models.CharField(max_length=250)
    external_state_type = models.CharField(max_length=120, blank=True)
    business_status = models.CharField(max_length=16, db_index=True)
    source_created_at = models.DateTimeField(null=True, blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    canceled_at = models.DateTimeField(null=True, blank=True)
    responsibility_normalized = models.CharField(max_length=20, blank=True)
    closing_code_raw = models.CharField(max_length=250, blank=True)
    priority_name = models.CharField(max_length=160, blank=True)
    service_name = models.CharField(max_length=250, blank=True)
    sla_name = models.CharField(max_length=250, blank=True)
    responsible_user_id = models.PositiveIntegerField(null=True, blank=True)
    cancellation_stage = models.CharField(max_length=24, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("snapshot", "external_id"), name="uniq_otrs_snap_ticket",
        )]
        indexes = [
            models.Index(fields=("snapshot", "queue_name", "business_status"), name="otrs_snap_q_status_idx"),
            models.Index(fields=("snapshot", "source_created_at"), name="otrs_snap_created_idx"),
        ]
        verbose_name = "ticket no snapshot OTRS"


class WeatherGridCache(WeatherHistoryFields):
    """Validated daily cells, independent of UF weights and operational tickets."""
    identity = models.CharField(max_length=64, unique=True)
    source = models.CharField(max_length=30, db_index=True)
    model = models.CharField(max_length=30)
    latitude = models.FloatField()
    longitude = models.FloatField()
    date_from = models.DateField()
    date_to = models.DateField()
    context = models.CharField(max_length=100)
    payload = models.JSONField(default=dict)
    collected_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=("source", "model", "date_from", "date_to"), name="weather_grid_range_idx")]


class WeatherRequestLog(models.Model):
    """Attempt accounting only; no URLs, credentials or provider bodies."""
    source = models.CharField(max_length=30, db_index=True)
    started_at = models.DateTimeField(default=timezone.now, db_index=True)
    locations = models.PositiveIntegerField(default=1)
    estimated_units = models.FloatField(default=1)
    status = models.CharField(max_length=24, default="attempted")


class WeatherHistoryRevision(models.Model):
    """Immutable snapshots written by the history service before/after revisions."""
    kind = models.CharField(max_length=8)
    object_id = models.PositiveBigIntegerField()
    version = models.PositiveIntegerField()
    snapshot = models.JSONField(default=dict)
    digest = models.CharField(max_length=64)
    stored_bytes = models.PositiveBigIntegerField(default=0)
    reason = models.CharField(max_length=240)
    request_id = models.CharField(max_length=36, blank=True, db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=("kind", "object_id", "version"), name="weather_history_version_unique")]


class OTRSOperationalConfigItemSnapshot(models.Model):
    ticket_snapshot = models.ForeignKey(
        OTRSOperationalTicketSnapshot, on_delete=models.CASCADE, related_name="config_items",
    )
    config_item_id = models.CharField(max_length=40)
    provider_name = models.CharField(max_length=300, blank=True)
    uf = models.CharField(max_length=100, blank=True)
    project = models.CharField(max_length=300, blank=True)
    legacy_project = models.CharField(max_length=300, blank=True)
    client = models.CharField(max_length=300, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=("ticket_snapshot", "config_item_id"), name="uniq_otrs_snap_ticket_ci",
        )]
        indexes = [
            models.Index(fields=("config_item_id", "ticket_snapshot"), name="otrs_snap_ci_ticket_idx"),
            models.Index(fields=("provider_name", "uf"), name="otrs_snap_provider_uf_idx"),
        ]
        verbose_name = "ConfigItem no snapshot OTRS"


class OperationalLinkIdentity(models.Model):
    """Auditable operational identity layer derived from CMDB, OTRS and manual review.

    Never mutates source CMDB/OTRS fields. Manual confirmations are preserved across
    future synchronizations; contradictory source updates flag a conflict for review.
    """

    class ReviewStatus(models.TextChoices):
        PENDING = "PENDING", "Pendente"
        AUTO_RESOLVED = "AUTO_RESOLVED", "Identificado automaticamente"
        CONFIRMED = "CONFIRMED", "Confirmado manualmente"
        NEEDS_REVIEW = "NEEDS_REVIEW", "Encaminhado para revisão"
        CONFIRMED_UNKNOWN = "CONFIRMED_UNKNOWN", "Desconhecido confirmado"

    class IssueType(models.TextChoices):
        NONE = "NONE", "Sem pendência"
        MISSING_OPERATOR = "MISSING_OPERATOR", "Sem operadora"
        MISSING_CLIENT_PROJECT = "MISSING_CLIENT_PROJECT", "Sem cliente / projeto"
        MISSING_BOTH = "MISSING_BOTH", "Sem operadora e cliente/projeto"
        CONFLICT = "CONFLICT", "Conflito entre fontes"
        OTHER_VERIFY = "OTHER_VERIFY", "Outras — verificar"

    link = models.OneToOneField(
        CMDBLinkMirror,
        on_delete=models.CASCADE,
        related_name="operational_identity",
    )
    review_status = models.CharField(
        max_length=24,
        choices=ReviewStatus.choices,
        default=ReviewStatus.PENDING,
        db_index=True,
    )
    issue_type = models.CharField(
        max_length=32,
        choices=IssueType.choices,
        default=IssueType.NONE,
        db_index=True,
    )
    contracting_client_raw = models.CharField(max_length=300, blank=True)
    contracting_client = models.CharField(max_length=300, blank=True, db_index=True)
    final_client = models.CharField(max_length=300, blank=True, db_index=True)
    business_project = models.CharField(max_length=300, blank=True, db_index=True)
    business_account = models.CharField(max_length=300, blank=True)
    business_id = models.CharField(max_length=80, blank=True, db_index=True)
    is_internal_arion = models.BooleanField(default=False, db_index=True)
    internal_detail = models.CharField(max_length=200, blank=True)
    confidence = models.CharField(max_length=16, default="UNCLASSIFIED", db_index=True)
    source = models.CharField(max_length=40, default="UNKNOWN", db_index=True)

    suggested_operator = models.CharField(max_length=300, blank=True)
    suggested_final_client = models.CharField(max_length=300, blank=True)
    suggested_project = models.CharField(max_length=300, blank=True)
    suggested_is_internal_arion = models.BooleanField(default=False)
    suggested_confidence = models.CharField(max_length=16, blank=True)
    suggested_source = models.CharField(max_length=40, blank=True)
    has_suggestion = models.BooleanField(default=False, db_index=True)

    has_conflict = models.BooleanField(default=False, db_index=True)
    conflict_reason = models.TextField(blank=True)
    evidence_summary = models.JSONField(default=dict, blank=True)
    related_ticket_count = models.PositiveIntegerField(default=0, db_index=True)

    is_manual_override = models.BooleanField(default=False, db_index=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="reviewed_link_identities",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True, db_index=True)
    review_note = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=("review_status", "issue_type"), name="opid_review_issue_idx"),
            models.Index(fields=("has_conflict", "has_suggestion"), name="opid_conflict_sugg_idx"),
            models.Index(fields=("is_internal_arion", "review_status"), name="opid_internal_rev_idx"),
        ]
        verbose_name = "identidade operacional do link"
        verbose_name_plural = "identidades operacionais dos links"

    def __str__(self):
        return f"{self.link_id} · {self.contracting_client or 'Sem operadora'} · {self.business_project or 'Sem projeto'}"


class OperationalIdentityRevision(models.Model):
    """Immutable audit trail for manual operational identity reviews."""

    class Action(models.TextChoices):
        CONFIRM_SUGGESTION = "CONFIRM_SUGGESTION", "Sugestão confirmada"
        MANUAL_UPDATE = "MANUAL_UPDATE", "Classificação manual"
        MARK_INTERNAL_ARION = "MARK_INTERNAL_ARION", "Marcado como infraestrutura ARION/POP"
        MARK_UNKNOWN = "MARK_UNKNOWN", "Confirmado como desconhecido"
        FORWARD_REVIEW = "FORWARD_REVIEW", "Encaminhado para revisão"
        REOPEN_AUTO = "REOPEN_AUTO", "Reaberto para classificação automática"

    identity = models.ForeignKey(
        OperationalLinkIdentity,
        on_delete=models.CASCADE,
        related_name="revisions",
    )
    link = models.ForeignKey(
        CMDBLinkMirror,
        on_delete=models.CASCADE,
        related_name="identity_revisions",
    )
    action = models.CharField(max_length=32, choices=Action.choices)
    previous_values = models.JSONField(default=dict, blank=True)
    new_values = models.JSONField(default=dict, blank=True)
    justification = models.TextField(blank=True)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="operational_identity_revisions",
    )
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ("-created_at", "-pk")
        verbose_name = "revisão de identidade operacional"
        verbose_name_plural = "revisões de identidade operacional"

    def __str__(self):
        return f"{self.link_id} · {self.get_action_display()}"


class OTRSBacklogCheckpoint(models.Model):
    """Low-cost, idempotent hourly backlog checkpoint captured from the local OTRS mirror."""

    scope_signature = models.CharField(max_length=512)
    slot_at = models.DateTimeField(db_index=True)
    captured_at = models.DateTimeField(db_index=True)
    support_open = models.PositiveIntegerField(default=0)
    support_pending = models.PositiveIntegerField(default=0)
    support_scheduled = models.PositiveIntegerField(default=0)
    support_over_24h = models.PositiveIntegerField(default=0)
    support_over_72h = models.PositiveIntegerField(default=0)
    cancellation_active = models.PositiveIntegerField(default=0)
    total_backlog = models.PositiveIntegerField(default=0)
    source_run = models.ForeignKey(
        IntegrationRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="backlog_checkpoints",
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("scope_signature", "slot_at"),
                name="uniq_otrs_backlog_checkpoint_slot",
            ),
        ]
        indexes = [
            models.Index(fields=("scope_signature", "captured_at"), name="otrs_backlog_cp_scope_at_idx"),
        ]
        ordering = ("slot_at", "pk")
        verbose_name = "checkpoint horário de backlog OTRS"
        verbose_name_plural = "checkpoints horários de backlog OTRS"

    def __str__(self):
        return f"{self.slot_at:%Y-%m-%d %H:%M} · backlog={self.total_backlog}"


class CMDBPlantMonthlySnapshot(models.Model):
    """Idempotent monthly snapshot of the active CMDB link plant for proportional analytics."""

    class Source(models.TextChoices):
        CMDB_SYNC = "CMDB_SYNC", "Sincronização CMDB"
        CMDB_IMPORT = "CMDB_IMPORT", "Importação CMDB (XLSX)"
        MANUAL_CAPTURE = "MANUAL_CAPTURE", "Captura administrativa"

    class CoverageStatus(models.TextChoices):
        CONFIRMED = "CONFIRMED", "Base confirmada"
        PARTIAL = "PARTIAL", "Cobertura parcial"

    month = models.DateField("mês de referência", unique=True, db_index=True)
    captured_at = models.DateTimeField("capturado em", db_index=True)
    source = models.CharField("fonte", max_length=24, choices=Source.choices, default=Source.CMDB_SYNC)
    coverage_status = models.CharField(
        "cobertura", max_length=24, choices=CoverageStatus.choices, default=CoverageStatus.CONFIRMED,
    )
    is_partial_month = models.BooleanField("mês em andamento", default=False)
    total_links = models.PositiveIntegerField(default=0)
    active_links = models.PositiveIntegerField(default=0)
    canceled_links = models.PositiveIntegerField(default=0)
    maintenance_links = models.PositiveIntegerField(default=0)
    source_run = models.ForeignKey(
        IntegrationRun,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="cmdb_plant_snapshots",
    )
    notes = models.CharField(max_length=255, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ("month",)
        verbose_name = "snapshot mensal da planta CMDB"
        verbose_name_plural = "snapshots mensais da planta CMDB"

    def __str__(self):
        return f"{self.month:%Y-%m} · ativos={self.active_links}/{self.total_links} ({self.get_coverage_status_display()})"


class CMDBPlantMonthlySlice(models.Model):
    """Dimensional slice (contracting operator × canonical project × UF) of a monthly plant snapshot."""

    snapshot = models.ForeignKey(
        CMDBPlantMonthlySnapshot,
        on_delete=models.CASCADE,
        related_name="slices",
    )
    contracting_client = models.CharField(max_length=120, blank=True, db_index=True)
    canonical_project = models.CharField(max_length=160, blank=True, db_index=True)
    uf = models.CharField(max_length=10, blank=True, db_index=True)
    total_links = models.PositiveIntegerField(default=0)
    active_links = models.PositiveIntegerField(default=0)
    canceled_links = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=("snapshot", "contracting_client", "canonical_project", "uf"),
                name="uniq_cmdb_plant_monthly_slice",
            ),
        ]
        indexes = [
            models.Index(fields=("snapshot", "contracting_client", "canonical_project"), name="cmdb_plant_slice_op_proj_idx"),
            models.Index(fields=("snapshot", "uf"), name="cmdb_plant_slice_uf_idx"),
        ]
        verbose_name = "recorte mensal da planta CMDB"
        verbose_name_plural = "recortes mensais da planta CMDB"

    def __str__(self):
        return f"{self.snapshot.month:%Y-%m} · {self.contracting_client or 'Sem operadora'} · {self.canonical_project or 'Sem projeto'} · {self.uf or '—'}"
