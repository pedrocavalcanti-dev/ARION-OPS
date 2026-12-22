from django.contrib import admin

from .models import (
    ClaroPBrokerEmailConfig,
    ClaroPBrokerEmailDispatch,
    ClaroPBrokerEvent,
    ClaroPBrokerJobRequest,
    ClaroPBrokerProjectAlias,
    ClaroPBrokerRecord,
)


@admin.register(ClaroPBrokerRecord)
class ClaroPBrokerRecordAdmin(admin.ModelAdmin):
    list_display = ("rec_id", "canonical_project", "client_raw", "state", "otrs_ticket_number", "operator_ticket_external", "is_historical_import", "collected_at")
    list_filter = ("state", "project_code", "is_historical_import")
    search_fields = ("rec_id", "client_raw", "claro_designation", "operator_designation", "otrs_ticket_number", "operator_ticket_external")
    readonly_fields = ("created_at", "updated_at")


@admin.register(ClaroPBrokerProjectAlias)
class ClaroPBrokerProjectAliasAdmin(admin.ModelAdmin):
    list_display = ("client_normalized", "project_code", "canonical_project", "requires_confirmation", "active")


@admin.register(ClaroPBrokerEmailConfig)
class ClaroPBrokerEmailConfigAdmin(admin.ModelAdmin):
    list_display = ("project_code", "canonical_project", "active", "auto_send_enabled", "updated_at")


@admin.register(ClaroPBrokerEmailDispatch)
class ClaroPBrokerEmailDispatchAdmin(admin.ModelAdmin):
    list_display = ("operation_id", "record", "provider_mode", "status", "created_at")
    list_filter = ("provider_mode", "status")


@admin.register(ClaroPBrokerEvent)
class ClaroPBrokerEventAdmin(admin.ModelAdmin):
    list_display = ("record", "action", "previous_state", "new_state", "actor_label", "created_at")
    list_filter = ("action",)


@admin.register(ClaroPBrokerJobRequest)
class ClaroPBrokerJobRequestAdmin(admin.ModelAdmin):
    list_display = ("pk", "job_type", "status", "requested_by", "created_at", "finished_at")
    list_filter = ("job_type", "status")
