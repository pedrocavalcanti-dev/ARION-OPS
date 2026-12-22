"""Comprehensive test suite for Claro PBroker Integration 1.0.

Covers all 18 operational, fault-injection, worker recovery, RBAC/Data Scope,
legacy import, and UI smoke test scenarios with zero real external calls.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
import sqlite3
import tempfile
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from aplicativos.auditoria.models import AuditEvent
from aplicativos.base_links.models import Operadora, Projeto
from aplicativos.configuracoes.access_control import bootstrap_access
from aplicativos.configuracoes.models import GroupDataScope
from aplicativos.integracoes.models import Integration, IntegrationLease, IntegrationRun, OTRSTicket
from aplicativos.integracoes.services.secrets import TestSecretProtector

from .clients.claro_portal import (
    ClaroPBrokerDisabledError,
    ClaroPBrokerTimeoutError,
    ClaroPBrokerUnavailableError,
    ClaroPBrokerUncertainSubmitError,
    ClaroPBrokerValidationError,
    ClaroPortalClient,
    HTTPResponseData,
    PAYLOAD_ALL_18_FIELDS,
    SimulatedClaroPortalClient,
    build_chromium_launch_args,
)
from .models import (
    ClaroPBrokerEmailConfig,
    ClaroPBrokerEmailDispatch,
    ClaroPBrokerEvent,
    ClaroPBrokerJobRequest,
    ClaroPBrokerOrigin,
    ClaroPBrokerProject,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .services.collection_service import persist_collected_recs
from .services.config_service import get_claro_pbroker_integration
from .services.email_service import dispatch_solicitation_email, render_solicitation_email
from .services.legacy_import import inspect_and_import_legacy_sqlite
from .services.normalization import ensure_default_aliases_and_email_configs
from .services.otrs_locator import locate_otrs_ticket_for_record
from .services.registration_service import register_ticket_on_claro
from .services.worker_service import (
    enqueue_job_request,
    recover_interrupted_executions,
    run_claro_pbroker_cycle,
    worker_tick,
)

User = get_user_model()


class FakeOTRSClient:
    def __init__(self, rows):
        self.rows = rows
        self.queries = 0

    def find_pbroker_tickets(self, *, rec_id, since, until, limit=25):
        self.queries += 1
        return list(self.rows)


class ClaroPBrokerCoreFlowsTests(TestCase):
    def setUp(self):
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        cfg = dict(self.integration.config)
        cfg.update({
            "simulation_mode": True,
            "allow_real_external": False,
            "operation_mode": "automatic",
            "max_retries": 3,
            "otrs_window_minutes": 30,
        })
        self.integration.config = cfg
        self.integration.save()
        ensure_default_aliases_and_email_configs()
        ClaroPBrokerEmailConfig.objects.filter(project_code=ClaroPBrokerProject.BB).update(
            recipients="bb-fila@empresa.example",
            cc="noc@empresa.example",
            active=True,
            auto_send_enabled=True,
        )
        ClaroPBrokerEmailConfig.objects.filter(project_code=ClaroPBrokerProject.CORREIOS).update(
            recipients="ect-fila@empresa.example",
            active=True,
            auto_send_enabled=True,
        )

    def _sample_item(self, rec_id="900101", cliente="BCO BRASIL", chamado=""):
        return {
            "num_recup": rec_id,
            "designacao": f"SPO-CLARO-{rec_id}",
            "designacao_operadora": f"BL000{rec_id}",
            "cliente": cliente,
            "host_interface_status": "down",
            "status": "A",
            "sintoma": "Queda de enlace principal sem resposta no CPE.",
            "data_abertura": "2026-12-22 10:00:00",
            "dh_registro_operadora": "2026-12-22 10:02:00",
            "atualizacao": "2026-12-22 10:05:00",
            "chamado_operadora": chamado,
            "iten_rec": 1,
            "operador": "Arion Broker",
            "cf_tm": "CF01",
        }

    # 1. Coleta de uma REC nova
    def test_collect_new_rec_and_canonical_project(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900101", "BCO BRASIL")])
        res = persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        self.assertEqual(res["created"], 1)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900101")
        self.assertEqual(rec.project_code, ClaroPBrokerProject.BB)
        self.assertEqual(rec.canonical_project, "Banco do Brasil")
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_SEND)
        self.assertTrue(rec.events.filter(action="COLLECTED").exists())

    # 2. Coleta repetida sem duplicidade
    def test_collect_repeated_rec_is_idempotent(self):
        fixtures = [self._sample_item("900102", "ECT")]
        client = SimulatedClaroPortalClient(fixtures=fixtures)
        first = persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        second = persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        self.assertEqual(first["created"], 1)
        self.assertEqual(second["created"], 0)
        self.assertEqual(second["unchanged"], 1)
        self.assertEqual(ClaroPBrokerRecord.objects.filter(rec_id="900102").count(), 1)

    # 3. REC já registrada na Claro
    def test_collect_rec_already_registered_suppresses_email(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900103", "BCO BRASIL", chamado="2026122200000103")])
        res = persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        self.assertEqual(res["created"], 1)
        self.assertEqual(res["already_registered"], 1)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900103")
        self.assertEqual(rec.state, ClaroPBrokerState.REGISTERED)
        self.assertEqual(rec.operator_ticket_external, "2026122200000103")
        send_res = dispatch_solicitation_email(rec, integration=self.integration)
        self.assertFalse(send_res["ok"])
        self.assertEqual(send_res["status"], "duplicate_prevented")

    # 4. Envio de e-mail simulado
    def test_dispatch_simulated_email_and_preview_match(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900104", "BCO BRASIL")])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900104")
        preview = render_solicitation_email(rec)
        self.assertIn("REC: 900104", preview["subject"])
        self.assertIn("BL: BL000900104", preview["subject"])
        self.assertIn("Queda de enlace principal", preview["html_body"])

        mail.outbox.clear()
        res = dispatch_solicitation_email(rec, integration=self.integration, origin=ClaroPBrokerOrigin.MANUAL)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "simulated")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_OTRS_TICKET)
        self.assertIsNotNone(rec.email_sent_at)
        self.assertTrue(rec.email_operation_key)
        self.assertEqual(ClaroPBrokerEmailDispatch.objects.filter(record=rec, status=ClaroPBrokerEmailDispatch.Status.SIMULATED).count(), 1)
        self.assertEqual(len(mail.outbox), 1)

    # 5. Localização de ticket OTRS
    def test_otrs_locator_finds_exact_unique_ticket(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900105", "BCO BRASIL")])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900105")
        dispatch_solicitation_email(rec, integration=self.integration)
        rec.refresh_from_db()

        fake_otrs = FakeOTRSClient([
            {
                "ticket_id": 55501,
                "ticket_number": "2026122200055501",
                "title": "[BANCO DO BRASIL] - SOLICITAÇÃO DE TRATATIVA - REC: 900105 - BL: BL000900105",
                "queue_name": "NOC - ATACADO",
                "state_name": "new",
                "create_time": timezone.now(),
                "article_subject": "REC: 900105",
                "article_from": "noc@arion.example",
                "article_body": "REC: 900105 BL: BL000900105",
            },
            # Partial collision REC: 9001059 must NOT match REC: 900105!
            {
                "ticket_id": 55502,
                "ticket_number": "2026122200055502",
                "title": "REC: 9001059",
                "queue_name": "NOC - ATACADO",
                "state_name": "new",
                "create_time": timezone.now(),
                "article_subject": "REC: 9001059",
                "article_from": "noc@arion.example",
                "article_body": "REC: 9001059",
            },
        ])
        loc = locate_otrs_ticket_for_record(rec, otrs_client=fake_otrs, simulation_mode=False)
        self.assertEqual(loc["status"], "located")
        self.assertEqual(loc["ticket_number"], "2026122200055501")
        rec.refresh_from_db()
        self.assertEqual(rec.otrs_ticket_number, "2026122200055501")
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_CLARO_REGISTRATION)

    # 6. Múltiplos candidatos OTRS
    def test_otrs_locator_multiple_candidates_requires_intervention(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900106", "BCO BRASIL")])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900106")
        dispatch_solicitation_email(rec, integration=self.integration)
        rec.refresh_from_db()

        fake_otrs = FakeOTRSClient([
            {
                "ticket_id": 601,
                "ticket_number": "2026122200000601",
                "title": "Solicitação REC: 900106 - BL: BL000900106",
                "queue_name": "NOC - ATACADO",
                "state_name": "open",
                "create_time": timezone.now(),
                "article_from": "noc@arion.example",
                "article_body": "REC: 900106 BL: BL000900106",
            },
            {
                "ticket_id": 602,
                "ticket_number": "2026122200000602",
                "title": "Solicitação duplicada REC: 900106 - BL: BL000900106",
                "queue_name": "NOC - ATACADO",
                "state_name": "open",
                "create_time": timezone.now(),
                "article_from": "noc@arion.example",
                "article_body": "REC: 900106 BL: BL000900106",
            },
        ])
        loc = locate_otrs_ticket_for_record(rec, otrs_client=fake_otrs, simulation_mode=False)
        self.assertEqual(loc["status"], "ambiguous")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.otrs_ticket_number, "")
        self.assertEqual(len(rec.otrs_candidates), 2)

    # 7. Expiração da janela de busca
    def test_otrs_locator_window_expired_requires_intervention(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900107", "BCO BRASIL")])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900107")
        dispatch_solicitation_email(rec, integration=self.integration)
        ClaroPBrokerRecord.objects.filter(pk=rec.pk).update(
            email_sent_at=timezone.now() - timedelta(minutes=45)
        )
        rec.refresh_from_db()

        fake_otrs = FakeOTRSClient([])
        loc = locate_otrs_ticket_for_record(rec, otrs_client=fake_otrs, window_minutes=30, simulation_mode=False)
        self.assertEqual(loc["status"], "expired")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.last_error_code, "otrs_window_expired")

    # 8. Registro Claro simulado + preservação dos 18 campos + confirmação pós-submissão
    def test_claro_registration_simulated_with_18_fields_and_post_confirmation(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900108", "BCO BRASIL")])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900108")
        rec.otrs_ticket_number = "2026122200000108"
        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec.save()

        reg = register_ticket_on_claro(rec, portal_client=client, integration=self.integration)
        self.assertTrue(reg["ok"])
        self.assertEqual(len(client.submitted_payloads), 1)
        payload = client.submitted_payloads[0]
        for field in PAYLOAD_ALL_18_FIELDS:
            self.assertIn(field, payload)
        self.assertEqual(payload["chamado_operadora"], "2026122200000108")
        self.assertEqual(payload["pu"], "2026122200000108")
        self.assertEqual(payload["observacoes"], "Em atendimento | Ticket: 2026122200000108")
        self.assertEqual(payload["empresa"], "ARION")
        self.assertEqual(payload["empresa_nome"], "ARION - SIMÉTRICO")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.REGISTERED)
        self.assertEqual(rec.operator_ticket_external, "2026122200000108")
        self.assertIsNotNone(rec.registered_at)

    # 9. Erro HTTP 422
    def test_claro_registration_http_422_goes_to_intervention_no_retry_loop(self):
        client = SimulatedClaroPortalClient(
            fixtures=[self._sample_item("900109", "BCO BRASIL")],
            edit_fault=ClaroPBrokerValidationError(error_code="http_422", http_status=422),
        )
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900109")
        rec.otrs_ticket_number = "2026122200000109"
        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec.save()

        reg = register_ticket_on_claro(rec, portal_client=client, integration=self.integration)
        self.assertFalse(reg["ok"])
        self.assertEqual(reg["status"], "validation_error")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.last_error_code, "http_422")
        self.assertIsNone(rec.next_attempt_at)

    # 10. Erro HTTP 503
    def test_claro_registration_http_503_goes_to_recoverable_with_backoff(self):
        client = SimulatedClaroPortalClient(
            fixtures=[self._sample_item("900110", "BCO BRASIL")],
            edit_fault=ClaroPBrokerUnavailableError(error_code="http_503", http_status=503),
        )
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900110")
        rec.otrs_ticket_number = "2026122200000110"
        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec.save()

        reg = register_ticket_on_claro(rec, portal_client=client, integration=self.integration)
        self.assertFalse(reg["ok"])
        self.assertEqual(reg["status"], "recoverable_error")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.RECOVERABLE_FAILURE)
        self.assertEqual(rec.failed_stage, ClaroPBrokerRecord.FailedStage.REGISTER)
        self.assertIsNotNone(rec.next_attempt_at)

    # 11. Timeout pré-submissão
    def test_claro_pre_submit_timeout_is_recoverable(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900111", "BCO BRASIL")])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900111")
        rec.otrs_ticket_number = "2026122200000111"
        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec.save()

        with patch.object(client, "get_rec_detail", side_effect=ClaroPBrokerTimeoutError(error_code="http_timeout")):
            reg = register_ticket_on_claro(rec, portal_client=client, integration=self.integration)
        self.assertFalse(reg["ok"])
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.RECOVERABLE_FAILURE)
        self.assertEqual(rec.last_error_code, "http_timeout")

    # 12. Falha após submissão com resultado indeterminado
    def test_claro_post_submit_uncertain_requires_reconciliation(self):
        client = SimulatedClaroPortalClient(
            fixtures=[self._sample_item("900112", "BCO BRASIL")],
            edit_fault=ClaroPBrokerUncertainSubmitError(error_code="post_http_timeout"),
            post_edit_commit=False,
        )
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900112")
        rec.otrs_ticket_number = "2026122200000112"
        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec.save()

        reg = register_ticket_on_claro(rec, portal_client=client, integration=self.integration)
        self.assertFalse(reg["ok"])
        self.assertEqual(reg["status"], "uncertain")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.last_error_code, "post_http_timeout")

    # Conflito de chamado já preenchido na Claro (sem sobrescrita silenciosa)
    def test_claro_registration_detects_external_ticket_conflict_no_overwrite(self):
        client = SimulatedClaroPortalClient(
            fixtures=[self._sample_item("900113", "BCO BRASIL")],
            detail_overrides={"900113": {"num_recup": "900113", "chamado_operadora": "2026122299999999"}},
        )
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900113")
        rec.otrs_ticket_number = "2026122200000113"
        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec.save()

        reg = register_ticket_on_claro(rec, portal_client=client, integration=self.integration)
        self.assertFalse(reg["ok"])
        self.assertEqual(reg["status"], "conflict")
        self.assertEqual(len(client.submitted_payloads), 0)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.last_error_code, "claro_ticket_conflict")

    # 13. Retry após expiração do backoff
    def test_worker_retries_recoverable_record_after_backoff_expires(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900114", "BCO BRASIL")])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="900114")
        rec.otrs_ticket_number = "2026122200000114"
        rec.state = ClaroPBrokerState.RECOVERABLE_FAILURE
        rec.failed_stage = ClaroPBrokerRecord.FailedStage.REGISTER
        rec.attempts = 1
        rec.next_attempt_at = timezone.now() - timedelta(minutes=1)
        rec.save()

        outcome = run_claro_pbroker_cycle(portal_client=client, force=True)
        self.assertEqual(outcome["claro_registered"], 1)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.REGISTERED)

    # 14 & 15. Interrupção do Worker e recuperação após reinicialização
    def test_worker_interrupted_registering_and_stuck_job_recovery(self):
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="900115",
            recovery_number="900115",
            client_raw="BCO BRASIL",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            otrs_ticket_number="2026122200000115",
            state=ClaroPBrokerState.REGISTERING,
        )
        ClaroPBrokerRecord.objects.filter(pk=rec.pk).update(
            updated_at=timezone.now() - timedelta(minutes=25)
        )
        job = ClaroPBrokerJobRequest.objects.create(
            job_type=ClaroPBrokerJobRequest.JobType.COLLECT,
            status=ClaroPBrokerJobRequest.Status.RUNNING,
            started_at=timezone.now() - timedelta(minutes=25),
        )

        # Simulate active lease blocking concurrent worker
        IntegrationLease.objects.update_or_create(
            key="claro_pbroker",
            defaults={"owner_token": "other-worker", "expires_at": timezone.now() + timedelta(minutes=5)},
        )
        busy = run_claro_pbroker_cycle(portal_client=SimulatedClaroPortalClient(fixtures=[]), force=True)
        self.assertTrue(busy["skipped"])
        self.assertEqual(busy["reason"], "lease_busy")

        # After lease expires (worker restart), recovery resolves stuck records & jobs safely
        IntegrationLease.objects.filter(key="claro_pbroker").update(expires_at=timezone.now() - timedelta(seconds=5))
        rec_report = recover_interrupted_executions(stale_minutes=10)
        self.assertEqual(rec_report["recovered_records"], 1)
        self.assertEqual(rec_report["recovered_jobs"], 1)
        rec.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.last_error_code, "worker_interrupted_registering")
        self.assertEqual(job.status, ClaroPBrokerJobRequest.Status.FAILED)

    # 16. Prevenção de envio duplicado e bloqueio após envio indeterminado
    def test_duplicate_email_and_uncertain_resend_are_blocked(self):
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="900116",
            recovery_number="900116",
            client_raw="BCO BRASIL",
            claro_designation="DESIG-116",
            operator_designation="BL116",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_SEND,
        )
        first = dispatch_solicitation_email(rec, integration=self.integration)
        self.assertTrue(first["ok"])
        second = dispatch_solicitation_email(rec, integration=self.integration)
        self.assertFalse(second["ok"])
        self.assertEqual(second["status"], "duplicate_prevented")

        # Indeterminate prior dispatch blocks automatic resend
        rec2 = ClaroPBrokerRecord.objects.create(
            rec_id="900117",
            recovery_number="900117",
            client_raw="BCO BRASIL",
            claro_designation="DESIG-117",
            operator_designation="BL117",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_SEND,
        )
        ClaroPBrokerEmailDispatch.objects.create(
            record=rec2,
            operation_id="PBK-900117-UNCERTAIN",
            subject="Teste",
            recipients_effective=["bb-fila@empresa.example"],
            status=ClaroPBrokerEmailDispatch.Status.UNCERTAIN,
        )
        blocked = dispatch_solicitation_email(rec2, integration=self.integration)
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["status"], "uncertain_blocked")
        rec2.refresh_from_db()
        self.assertEqual(rec2.state, ClaroPBrokerState.NEEDS_INTERVENTION)

    # 18. Histórico completo ponta-a-ponta (Coleta -> E-mail -> OTRS RO -> Registro Claro)
    def test_full_end_to_end_lifecycle_audit_and_event_history(self):
        client = SimulatedClaroPortalClient(fixtures=[self._sample_item("900118", "BCO BRASIL")])
        fake_otrs = FakeOTRSClient([
            {
                "ticket_id": 88018,
                "ticket_number": "2026122200088018",
                "title": "[BANCO DO BRASIL] - SOLICITAÇÃO DE TRATATIVA - REC: 900118 - BL: BL000900118",
                "queue_name": "NOC - ATACADO",
                "state_name": "new",
                "create_time": timezone.now(),
                "article_from": "noc@arion.example",
                "article_body": "REC: 900118 BL: BL000900118",
            }
        ])
        outcome = run_claro_pbroker_cycle(portal_client=client, otrs_client=fake_otrs, force=True)
        self.assertEqual(outcome["collected_created"], 1)
        self.assertEqual(outcome["emails_sent"], 1)
        self.assertEqual(outcome["otrs_located"], 1)
        self.assertEqual(outcome["claro_registered"], 1)

        rec = ClaroPBrokerRecord.objects.get(rec_id="900118")
        self.assertEqual(rec.state, ClaroPBrokerState.REGISTERED)
        actions = list(rec.events.order_by("pk").values_list("action", flat=True))
        self.assertIn("COLLECTED", actions)
        self.assertIn("EMAIL_SIMULATED", actions)
        self.assertIn("OTRS_TICKET_LOCATED", actions)
        self.assertIn("REGISTERED_SIMULATED", actions)
        self.assertTrue(AuditEvent.objects.filter(module="Claro PBroker", object_id=str(rec.pk)).exists())

    # Guarda contra chamadas externas reais quando desabilitado
    def test_real_client_blocked_when_disabled(self):
        real_client = ClaroPortalClient(username="u", password="p", allow_real_external=False)
        with self.assertRaises(ClaroPBrokerDisabledError):
            real_client.list_recs()

        # Verify HTTP 401 refresh + 503 retry with injected http_requester
        calls = {"login": 0, "http": 0}

        def fake_login(_u, _p, _l, _a, _t):
            calls["login"] += 1
            return f"tok-{calls['login']}"

        def fake_http(method, url, payload=None, headers=None, timeout=30):
            calls["http"] += 1
            if calls["http"] == 1:
                return HTTPResponseData(401, '{"message":"Unauthenticated."}')
            if calls["http"] == 2:
                return HTTPResponseData(503, '{"message":"Service Unavailable"}')
            return HTTPResponseData(200, '{"rows":[{"num_recup":"777"}]}')

        client = ClaroPortalClient(
            username="u",
            password="p",
            max_retries=2,
            backoff_base_seconds=0.0,
            http_requester=fake_http,
            login_transport=fake_login,
            sleep_fn=lambda _s: None,
        )
        rows = client.list_recs()
        self.assertEqual(len(rows), 1)
        self.assertEqual(calls["login"], 2)


class ClaroPBrokerRBACDataScopeAndUITests(TestCase):
    def setUp(self):
        bootstrap_access()
        self.op_claro = Operadora.objects.create(name="CLARO", normalized_name="claro")
        self.op_vivo = Operadora.objects.create(name="VIVO", normalized_name="vivo")
        self.proj_bb = Projeto.objects.create(name="Banco do Brasil", normalized_name="banco do brasil")
        self.proj_ect = Projeto.objects.create(name="Correios", normalized_name="correios")

        self.rec_bb = ClaroPBrokerRecord.objects.create(
            rec_id="800001",
            recovery_number="800001",
            client_raw="BCO BRASIL",
            claro_designation="DESIG-BB-1",
            operator_designation="BL-BB-1",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        self.rec_ect = ClaroPBrokerRecord.objects.create(
            rec_id="800002",
            recovery_number="800002",
            client_raw="ECT",
            claro_designation="DESIG-ECT-2",
            operator_designation="BL-ECT-2",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )

        # User scoped ONLY to CLARO + Banco do Brasil (must NOT see Correios!)
        self.scoped_group = Group.objects.create(name="Scoped Claro BB")
        view_perm = Permission.objects.get(codename="view_pbroker_recs")
        op_perm = Permission.objects.get(codename="operate_pbroker_recs")
        self.scoped_group.permissions.add(view_perm, op_perm)
        scope = GroupDataScope.objects.create(group=self.scoped_group, mode=GroupDataScope.Mode.CUSTOM)
        scope.allowed_operators.add(self.op_claro)
        scope.allowed_projects.add(self.proj_bb)
        self.scoped_user = User.objects.create_user(username="scoped_bb", password="StrongPassword!123")
        self.scoped_user.groups.add(self.scoped_group)

        # User scoped ONLY to VIVO + Banco do Brasil (intersection with CLARO = empty!)
        self.vivo_group = Group.objects.create(name="Scoped Vivo Only")
        self.vivo_group.permissions.add(view_perm)
        vivo_scope = GroupDataScope.objects.create(group=self.vivo_group, mode=GroupDataScope.Mode.CUSTOM)
        vivo_scope.allowed_operators.add(self.op_vivo)
        vivo_scope.allowed_projects.add(self.proj_bb)
        self.vivo_user = User.objects.create_user(username="scoped_vivo", password="StrongPassword!123")
        self.vivo_user.groups.add(self.vivo_group)

        # User without permission
        self.no_perm_user = User.objects.create_user(username="noperm", password="StrongPassword!123")

        # Superuser
        self.admin_user = User.objects.create_superuser(username="admin_pb", email="admin@arion.local", password="StrongPassword!123")

    # 17. RBAC e Data Scope
    def test_rbac_and_data_scope_enforced_across_views_and_batch_actions(self):
        # User without view_pbroker_recs gets 403
        self.client.force_login(self.no_perm_user)
        self.assertEqual(self.client.get(reverse("claro_pbroker:index")).status_code, 403)
        self.assertEqual(self.client.get(reverse("claro_pbroker:detail", args=["800001"])).status_code, 403)

        # User scoped to CLARO + Banco do Brasil sees 800001 and gets 404 on 800002 (Correios)
        self.client.force_login(self.scoped_user)
        resp = self.client.get(reverse("claro_pbroker:index"))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "800001")
        self.assertNotContains(resp, "800002")
        self.assertEqual(self.client.get(reverse("claro_pbroker:detail", args=["800001"])).status_code, 200)
        self.assertEqual(self.client.get(reverse("claro_pbroker:detail", args=["800002"])).status_code, 404)

        # Manual POST targeting out-of-scope REC is blocked (404)
        self.assertEqual(
            self.client.post(reverse("claro_pbroker:assign-owner", args=["800002"])).status_code,
            404,
        )
        # Discard without discard_pbroker_recs gets 403
        self.assertEqual(
            self.client.post(reverse("claro_pbroker:discard", args=["800001"]), {"reason": "Teste indevido"}).status_code,
            403,
        )

        # User scoped to VIVO + Banco do Brasil sees ZERO Claro RECs (intersection!)
        self.client.force_login(self.vivo_user)
        resp_vivo = self.client.get(reverse("claro_pbroker:index"))
        self.assertEqual(resp_vivo.status_code, 200)
        self.assertNotContains(resp_vivo, "800001")
        self.assertNotContains(resp_vivo, "800002")
        self.assertEqual(self.client.get(reverse("claro_pbroker:detail", args=["800001"])).status_code, 404)

    def test_integrations_hub_and_operational_smoke(self):
        self.client.force_login(self.admin_user)
        for url in (
            reverse("painel:index"),
            reverse("configuracoes:integracoes:home"),
            reverse("configuracoes:integracoes:claro-pbroker"),
            f"{reverse('configuracoes:integracoes:claro-pbroker')}?tab=configuration",
            f"{reverse('configuracoes:integracoes:claro-pbroker')}?tab=diagnostics",
            f"{reverse('configuracoes:integracoes:claro-pbroker')}?tab=operation",
            reverse("claro_pbroker:index"),
            reverse("claro_pbroker:summary-api"),
            reverse("claro_pbroker:detail", args=["800001"]),
        ):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, f"Unexpected status for {url}")

        # Test read-only connection test in simulation mode
        test_resp = self.client.post(reverse("configuracoes:integracoes:claro-pbroker-test"))
        self.assertEqual(test_resp.status_code, 302)
        self.assertTrue(IntegrationRun.objects.filter(integration__key=Integration.Key.CLARO_PBROKER, operation=IntegrationRun.Operation.TEST).exists())

        # Test pause / resume without disabling other integrations
        pause_resp = self.client.post(reverse("configuracoes:integracoes:claro-pbroker-pause"))
        self.assertEqual(pause_resp.status_code, 302)
        integration = get_claro_pbroker_integration()
        self.assertTrue(integration.config["paused"])

        # Test saving protected credentials with test secret protector
        with patch("aplicativos.claro_pbroker.integration_views.get_secret_protector", return_value=TestSecretProtector()):
            save_resp = self.client.post(
                reverse("configuracoes:integracoes:claro-pbroker-save"),
                {
                    "enabled": "",
                    "simulation_mode": "on",
                    "allow_real_external": "",
                    "operation_mode": "manual",
                    "require_confirmation_diversos": "on",
                    "portal_url": "https://nocclaro.com.br/pbroker/#/",
                    "login_url": "https://nocclaro.com.br/pbroker/#/login",
                    "api_base_url": "https://nocclaro.com.br/Webservice/pbrokerApi/api",
                    "username": "portal_user",
                    "password": "SuperSecretPassword!99",
                    "collect_interval_seconds": "60",
                    "timeout_seconds": "30",
                    "max_retries": "3",
                    "backoff_base_minutes": "2",
                    "max_concurrency": "1",
                    "otrs_window_minutes": "30",
                    "email_provider": "simulated",
                    "smtp_port": "587",
                },
            )
            self.assertEqual(save_resp.status_code, 302)
        integration.refresh_from_db()
        self.assertTrue(integration.credentials_configured)
        self.assertNotIn("SuperSecretPassword!99", integration.secret_ciphertext)
        # Ensure secret never leaks in detail HTML
        cfg_page = self.client.get(f"{reverse('configuracoes:integracoes:claro-pbroker')}?tab=configuration")
        self.assertNotContains(cfg_page, "SuperSecretPassword!99")

        # Logical discard preserves record and audits justification
        discard_resp = self.client.post(
            reverse("claro_pbroker:discard", args=["800001"]),
            {"reason": "Circuito já tratado diretamente no atendimento."},
        )
        self.assertEqual(discard_resp.status_code, 302)
        self.rec_bb.refresh_from_db()
        self.assertEqual(self.rec_bb.state, ClaroPBrokerState.DISCARDED)
        self.assertEqual(self.rec_bb.discard_reason, "Circuito já tratado diretamente no atendimento.")


class ClaroPBrokerLegacyImporterTests(TestCase):
    def _create_synthetic_legacy_sqlite(self, db_path: Path):
        conn = sqlite3.connect(str(db_path))
        conn.executescript(
            """
            CREATE TABLE core_broker_ticketrec (
                id INTEGER PRIMARY KEY,
                rec_id VARCHAR(20) UNIQUE,
                designacao_claro VARCHAR(100),
                bl_dados VARCHAR(100),
                cliente VARCHAR(100),
                chamado_operadora VARCHAR(50),
                ticket_otrs VARCHAR(30),
                data_abertura_portal DATETIME,
                data_registro_operadora DATETIME,
                data_atualizacao_portal DATETIME,
                projeto VARCHAR(20),
                status_interface VARCHAR(20),
                status_equip VARCHAR(20),
                sintoma TEXT,
                status_envio VARCHAR(15),
                data_coleta DATETIME,
                data_envio DATETIME,
                origem_coleta VARCHAR(15),
                origem_envio VARCHAR(15),
                coletado_por VARCHAR(150),
                enviado_por VARCHAR(150)
            );
            CREATE TABLE comunicacao_configemailprojeto (
                id INTEGER PRIMARY KEY,
                projeto VARCHAR(20) UNIQUE,
                destinatarios TEXT,
                cc TEXT,
                ativo BOOLEAN
            );
            CREATE TABLE auth_user (id INTEGER PRIMARY KEY, username VARCHAR(150), password VARCHAR(128));
            INSERT INTO auth_user VALUES (1, 'legacy_admin', 'pbkdf2_sha256$never_import');
            INSERT INTO comunicacao_configemailprojeto VALUES (1, 'BB', 'bb@example.invalid', '', 1);
            INSERT INTO comunicacao_configemailprojeto VALUES (2, 'CORREIOS', 'ect@example.invalid', '', 1);
            INSERT INTO core_broker_ticketrec VALUES (
                10, '500001', 'SPO-001', 'BL-500001', 'BCO BRASIL', '20260501000001', '20260501000001',
                '2026-05-01 08:00:00', '2026-05-01 08:05:00', NULL, 'BB', 'down', 'A', 'Sem ping',
                'REGISTRADO', '2026-05-01 08:06:00', '2026-05-01 08:07:00', 'AUTOMATICA', 'AUTOMATICA', 'robô', 'robô'
            );
            INSERT INTO core_broker_ticketrec VALUES (
                11, '500002', 'RJO-002', 'BL-500002', 'ECT', '', '',
                '2026-05-02 09:00:00', '2026-05-02 09:05:00', NULL, 'CORREIOS', 'down', 'A', 'Queda',
                'ERRO_OTRS', '2026-05-02 09:06:00', '2026-05-02 09:07:00', 'AUTOMATICA', 'AUTOMATICA', 'robô', 'robô'
            );
            """
        )
        conn.commit()
        conn.close()

    def test_legacy_importer_dry_run_apply_idempotent_and_rejects_sqlite33(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "db.sqlite3"
            backup_path = Path(tmp) / "db.sqlite33"
            self._create_synthetic_legacy_sqlite(db_path)
            backup_path.write_bytes(db_path.read_bytes())

            # Reject secondary backup db.sqlite33
            with self.assertRaises(ValueError):
                inspect_and_import_legacy_sqlite(backup_path, apply=False)

            # Dry-run writes nothing
            dry = inspect_and_import_legacy_sqlite(db_path, apply=False)
            self.assertEqual(dry["mode"], "dry_run")
            self.assertEqual(dry["source_recs_total"], 2)
            self.assertEqual(dry["recs_would_create"], 2)
            self.assertEqual(ClaroPBrokerRecord.objects.count(), 0)

            # Apply in isolated test DB imports idempotently and never triggers automations
            applied = inspect_and_import_legacy_sqlite(db_path, apply=True)
            self.assertEqual(applied["recs_created"], 2)
            self.assertFalse(applied["automation_triggered"])
            self.assertEqual(ClaroPBrokerRecord.objects.filter(is_historical_import=True).count(), 2)
            self.assertEqual(ClaroPBrokerEmailDispatch.objects.count(), 0)
            self.assertFalse(User.objects.filter(username="legacy_admin").exists())

            # Second run is 100% idempotent
            second = inspect_and_import_legacy_sqlite(db_path, apply=True)
            self.assertEqual(second["recs_created"], 0)
            self.assertEqual(second["recs_already_present"], 2)

            # Worker MUST NOT process imported historical records!
            integration = get_claro_pbroker_integration()
            integration.enabled = True
            integration.config = {**integration.config, "simulation_mode": True, "operation_mode": "automatic"}
            integration.save()
            outcome = run_claro_pbroker_cycle(
                portal_client=SimulatedClaroPortalClient(fixtures=[]),
                force=True,
            )
            self.assertEqual(outcome["emails_sent"], 0)
            self.assertEqual(outcome["claro_registered"], 0)


class ClaroPBrokerSafetyAndIsolationTests(TestCase):
    def setUp(self):
        bootstrap_access()
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        self.integration.config = {
            **self.integration.config,
            "simulation_mode": True,
            "allow_real_external": False,
            "operation_mode": "manual",
            "email_provider": "simulated",
        }
        self.integration.save()
        ensure_default_aliases_and_email_configs()
        ClaroPBrokerEmailConfig.objects.filter(project_code=ClaroPBrokerProject.BB).update(
            recipients="bb-sim@arion.local",
            active=True,
            auto_send_enabled=True,
        )
        self.admin = User.objects.create_superuser("homolog_test_admin", "dev@arion.local", "StrongPass!2026#Dev")

    def test_manual_mode_requires_approval_for_email_and_claro_registration(self):
        client = SimulatedClaroPortalClient(fixtures=[
            {
                "num_recup": "SIM-MAN-001",
                "designacao": "SPO-SIM-MAN-001",
                "designacao_operadora": "BL-SIM-MAN-001",
                "cliente": "BCO BRASIL",
                "host_interface_status": "down",
                "status": "A",
                "sintoma": "[SIMULAÇÃO] Teste de aprovação manual.",
                "data_abertura": "2026-12-22 10:00:00",
                "dh_registro_operadora": "2026-12-22 10:02:00",
                "chamado_operadora": "",
            }
        ])
        # Automatic worker cycle in manual mode collects, but MUST NOT send email or register on Claro
        outcome = run_claro_pbroker_cycle(portal_client=client, force=True)
        self.assertEqual(outcome["collected_created"], 1)
        self.assertEqual(outcome["emails_sent"], 0)
        self.assertEqual(outcome["claro_registered"], 0)

        rec = ClaroPBrokerRecord.objects.get(rec_id="SIM-MAN-001")
        self.assertTrue(rec.is_simulated)
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_CONFIRMATION)

        # Even if OTRS ticket is linked, manual worker cycle MUST NOT auto-register on Claro
        rec.otrs_ticket_number = "2026122299000001"
        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec.save()
        outcome2 = run_claro_pbroker_cycle(portal_client=client, force=True)
        self.assertEqual(outcome2["claro_registered"], 0)
        self.assertEqual(len(client.submitted_payloads), 0)

        # Explicit operator approval in UI submits and confirms (simulated)
        self.client.force_login(self.admin)
        with patch("aplicativos.claro_pbroker.services.registration_service.build_claro_portal_client", return_value=client):
            resp = self.client.post(
                reverse("claro_pbroker:approve-register", args=[rec.rec_id]),
                {"confirm_register": "yes"},
            )
        self.assertEqual(resp.status_code, 302)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.REGISTERED)

    def test_simulated_record_permanently_blocked_from_real_external_operations(self):
        client = SimulatedClaroPortalClient(fixtures=[
            {
                "num_recup": "SIM-ISO-002",
                "designacao": "SPO-SIM-ISO-002",
                "designacao_operadora": "BL-SIM-ISO-002",
                "cliente": "BCO BRASIL",
                "host_interface_status": "down",
                "status": "A",
                "sintoma": "[SIMULAÇÃO] Registro fictício isolado.",
                "data_abertura": "2026-12-22 10:10:00",
                "dh_registro_operadora": "2026-12-22 10:12:00",
                "chamado_operadora": "",
            }
        ])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="SIM-ISO-002")
        self.assertTrue(rec.is_simulated)
        self.assertEqual(rec.legacy_source, "simulation")

        # Simulate later switching integration to REAL mode
        self.integration.config = {
            **self.integration.config,
            "simulation_mode": False,
            "allow_real_external": True,
            "operation_mode": "automatic",
            "email_provider": "smtp_custom",
            "smtp_host": "smtp.example.invalid",
            "email_from": "noc@example.invalid",
        }
        self.integration.save()

        # Email send MUST be permanently blocked for simulated record
        mail_res = dispatch_solicitation_email(rec, integration=self.integration)
        self.assertFalse(mail_res["ok"])
        self.assertEqual(mail_res["status"], "blocked_simulated_real")

        # Claro registration MUST be permanently blocked for simulated record
        rec.otrs_ticket_number = "2026122299000002"
        rec.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec.save()
        real_client = ClaroPortalClient(username="u", password="p", allow_real_external=True)
        reg_res = register_ticket_on_claro(rec, portal_client=real_client, integration=self.integration)
        self.assertFalse(reg_res["ok"])
        self.assertEqual(reg_res["status"], "blocked_simulated_real")

    def test_claro_failure_and_timeout_do_not_block_cmdb_or_otrs_worker_cycles(self):
        from aplicativos.integracoes.management.commands.integration_worker import Command as WorkerCommand
        from aplicativos.integracoes.services.sync_lock import Lease
        from io import StringIO

        # Inject timeout on Claro PBroker
        failing_client = SimulatedClaroPortalClient(list_fault=ClaroPBrokerTimeoutError(error_code="http_timeout"))
        failed_outcome = run_claro_pbroker_cycle(portal_client=failing_client, force=True)
        self.assertTrue(failed_outcome["failed"])

        # CMDB and OTRS leases remain completely free and unaffected
        cmdb_lease = Lease("cmdb")
        otrs_lease = Lease("otrs")
        self.assertTrue(cmdb_lease.acquire())
        self.assertTrue(otrs_lease.acquire())
        cmdb_lease.release()
        otrs_lease.release()

        # integration_worker catches Claro exceptions without crashing CMDB/OTRS scheduling
        cmd = WorkerCommand(stdout=StringIO(), stderr=StringIO())
        with patch("aplicativos.claro_pbroker.services.worker_service.worker_tick", side_effect=ClaroPBrokerTimeoutError()):
            cmd._claro_pbroker(timezone.now())
        self.assertIn("[CLARO PBROKER]", cmd.stderr.getvalue())

        # Recovery succeeds cleanly on next cycle
        ok_outcome = run_claro_pbroker_cycle(portal_client=SimulatedClaroPortalClient(fixtures=[]), force=True)
        self.assertFalse(ok_outcome.get("failed", False))

    def test_chromium_launch_args_preserve_sandbox_by_default(self):
        import os
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CLARO_PBROKER_CHROMIUM_DISABLE_SANDBOX", None)
            args = build_chromium_launch_args()
            self.assertNotIn("--no-sandbox", args)
            self.assertIn("--disable-dev-shm-usage", args)
        with patch.dict(os.environ, {"CLARO_PBROKER_CHROMIUM_DISABLE_SANDBOX": "true"}, clear=False):
            args_opt_in = build_chromium_launch_args()
            self.assertIn("--no-sandbox", args_opt_in)


class ClaroPBrokerOfficialEmailTemplateTests(TestCase):
    def setUp(self):
        bootstrap_access()
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        self.integration.config = {
            **self.integration.config,
            "simulation_mode": True,
            "allow_real_external": False,
            "operation_mode": "manual",
            "email_provider": "simulated",
        }
        self.integration.save()
        ensure_default_aliases_and_email_configs()
        ClaroPBrokerEmailConfig.objects.filter(project_code=ClaroPBrokerProject.BB).update(
            recipients="sim-bb@homolog.invalid",
            cc="sim-noc@homolog.invalid",
            active=True,
            auto_send_enabled=False,
        )
        self.admin = User.objects.create_superuser("email_tpl_admin", "dev@arion.local", "StrongPass!2026#Tpl")

    def test_official_template_preserves_visual_identity_for_all_projects(self):
        cases = (
            (ClaroPBrokerProject.BB, "bb", "PROJETO BANCO DO BRASIL", "BANCO DO BRASIL", 'alt="Banco do Brasil"'),
            (ClaroPBrokerProject.CAIXA, "caixa", "PROJETO CAIXA ECONÔMICA FEDERAL", "CAIXA ECONÔMICA FEDERAL", 'alt="Caixa Econômica"'),
            (ClaroPBrokerProject.CORREIOS, "correios", "PROJETO CORREIOS (ECT)", "CORREIOS (ECT)", 'alt="Correios"'),
            (ClaroPBrokerProject.CARREFOUR, "carrefour", "PROJETO CARREFOUR", "CARREFOUR", 'alt="Carrefour"'),
            (ClaroPBrokerProject.DIVERSOS, "diversos", "PROJETO DIVERSOS / TRIAGEM", "DIVERSOS / TRIAGEM", "<span>❖</span>"),
        )
        for pcode, slug, header_title, subject_proj, logo_marker in cases:
            rec = ClaroPBrokerRecord(
                rec_id=f"SIM-TPL-{slug.upper()}",
                recovery_number=f"SIM-TPL-{slug.upper()}",
                client_raw="BCO BRASIL",
                claro_designation="SPO-DESIG-100",
                operator_designation="BL000100",
                project_code=pcode,
                canonical_project=header_title,
                interface_status="down",
                symptom="Sem comunicação no CPE principal.",
                portal_opened_at=timezone.now(),
            )
            rendered = render_solicitation_email(rec)
            self.assertEqual(
                rendered["subject"],
                f"[{subject_proj}] - SOLICITAÇÃO DE TRATATIVA - REC: {rec.rec_id} - BL: BL000100",
            )
            html = rendered["html_body"]
            self.assertIn(f'<div class="top-bar {slug}">', html)
            self.assertIn(header_title, html)
            self.assertIn(logo_marker, html)
            self.assertIn("Solicitação de tratativa", html)
            self.assertIn("Rec ID", html)
            self.assertIn("Link / BL dados", html)
            self.assertIn("Chamado Arion", html)
            self.assertIn("Sem chamado registrado", html)
            self.assertIn("Status interface", html)
            self.assertIn("Data no portal (Claro)", html)
            self.assertIn("Sintoma extraído", html)
            self.assertIn("Ver no portal Claro", html)
            self.assertIn("Gerado automaticamente · Arion Broker", html)
            self.assertIn("Pedro Cavalcanti", html)
            # Clean plain-text alternative must not contain CSS rules
            self.assertNotIn("box-sizing: border-box", rendered["text_body"])
            self.assertIn(rec.rec_id, rendered["text_body"])

    def test_official_template_handles_missing_fields_without_inventing_and_escapes_html(self):
        rec = ClaroPBrokerRecord(
            rec_id="SIM-XSS-001",
            recovery_number="SIM-XSS-001",
            client_raw='<script>alert("xss")</script>',
            claro_designation="",
            operator_designation="",
            project_code=ClaroPBrokerProject.DIVERSOS,
            canonical_project="Diversos",
            interface_status="",
            symptom="Linha 1\n<b>negrito</b> & <img src=x onerror=alert(1)>",
            portal_opened_at=None,
            operator_registered_at=None,
            portal_updated_at=None,
            collected_at=None,
        )
        rendered = render_solicitation_email(rec)
        html = rendered["html_body"]
        # Malicious HTML must be escaped
        self.assertNotIn("<script>alert", html)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html)
        self.assertNotIn("<img src=x", html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)
        self.assertIn("<br>", html)
        # Missing fields must display honest fallback without inventing values
        self.assertIn("Não informada", html)
        self.assertIn("Não informado", html)
        self.assertIn("Sem chamado registrado", html)
        self.assertNotIn('<div class="pill">', html)

    def test_preview_html_matches_sent_email_html_exactly(self):
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="SIM-PARITY-001",
            recovery_number="SIM-PARITY-001",
            client_raw="BCO BRASIL",
            claro_designation="SPO-PARITY-1",
            operator_designation="BL-PARITY-1",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            interface_status="down",
            symptom="Queda total de link.",
            legacy_source="simulation",
            claro_payload_meta={"simulated": True},
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        fixed_now = timezone.now()
        mail.outbox.clear()
        with patch("aplicativos.claro_pbroker.services.email_service.timezone.now", return_value=fixed_now):
            preview = render_solicitation_email(rec)
            result = dispatch_solicitation_email(
                rec,
                integration=self.integration,
                origin=ClaroPBrokerOrigin.MANUAL,
                actor=self.admin,
            )
        self.assertTrue(result["ok"])
        self.assertEqual(len(mail.outbox), 1)
        sent_msg = mail.outbox[0]
        self.assertEqual(sent_msg.subject, preview["subject"])
        self.assertEqual(sent_msg.to, ["sim-bb@homolog.invalid"])
        self.assertEqual(sent_msg.cc, ["sim-noc@homolog.invalid"])
        html_alt = next(body for body, mimetype in sent_msg.alternatives if mimetype == "text/html")
        self.assertEqual(html_alt, preview["html_body"])

    def test_full_simulated_flow_collect_classify_preview_approve_send_otrs_register(self):
        sim_client = SimulatedClaroPortalClient(fixtures=[
            {
                "num_recup": "SIM-FLOW-777",
                "designacao": "SPO-CLARO-FLOW-777",
                "designacao_operadora": "BL-FLOW-777",
                "cliente": "CLIENTE NAO MAPEADO FLOW",
                "host_interface_status": "down",
                "status": "A",
                "sintoma": "Perda total de conectividade no roteador principal.",
                "data_abertura": "2026-12-22 10:15:00",
                "dh_registro_operadora": "2026-12-22 10:17:00",
                "chamado_operadora": "",
            }
        ])
        # 1. Coleta Claro
        col = persist_collected_recs(sim_client.list_recs(), portal_client=sim_client, integration=self.integration, actor=self.admin)
        self.assertEqual(col["created"], 1)
        rec = ClaroPBrokerRecord.objects.get(rec_id="SIM-FLOW-777")
        self.assertEqual(rec.project_code, ClaroPBrokerProject.DIVERSOS)
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_CONFIRMATION)

        # 2. Classificação manual para Banco do Brasil via UI
        self.client.force_login(self.admin)
        cls_resp = self.client.post(
            reverse("claro_pbroker:classify", args=[rec.rec_id]),
            {"project_code": ClaroPBrokerProject.BB, "justification": "Classificado para BB em homologação."},
        )
        self.assertEqual(cls_resp.status_code, 302)
        rec.refresh_from_db()
        self.assertEqual(rec.project_code, ClaroPBrokerProject.BB)

        # 3. Pré-visualização do e-mail na página de detalhe
        detail_resp = self.client.get(reverse("claro_pbroker:detail", args=[rec.rec_id]))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "PROJETO BANCO DO BRASIL")
        self.assertContains(detail_resp, "REC: SIM-FLOW-777 - BL: BL-FLOW-777")

        # 4. Aprovação humana + envio simulado
        mail.outbox.clear()
        send_resp = self.client.post(
            reverse("claro_pbroker:approve-send", args=[rec.rec_id]),
            {"confirm_send": "yes"},
        )
        self.assertEqual(send_resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        sent_msg = mail.outbox[0]

        # 5. Localização OTRS usando o corpo real gerado pelo modelo oficial (mesmo com título truncado!)
        rec.refresh_from_db()
        fake_otrs = FakeOTRSClient([
            {
                "ticket_id": 77701,
                "ticket_number": "2026122200077701",
                "title": "[BANCO DO BRASIL] - SOLICITAÇÃO DE TRAT...",  # título truncado pelo OTRS
                "queue_name": "NOC - ATACADO",
                "state_name": "new",
                "create_time": timezone.now(),
                "article_subject": sent_msg.subject,
                "article_from": sent_msg.from_email,
                "article_body": sent_msg.body,
            }
        ])
        loc = locate_otrs_ticket_for_record(rec, otrs_client=fake_otrs, simulation_mode=False, actor=self.admin)
        self.assertEqual(loc["status"], "located")
        self.assertEqual(loc["ticket_number"], "2026122200077701")

        # Also prove body-only correlation ("Rec ID\nSIM-FLOW-777") works even if subject were absent
        fake_otrs_body_only = FakeOTRSClient([
            {
                "ticket_id": 77702,
                "ticket_number": "2026122200077702",
                "title": "Chamado sem REC no titulo",
                "queue_name": "NOC - ATACADO",
                "state_name": "new",
                "create_time": timezone.now(),
                "article_subject": "Solicitação",
                "article_from": sent_msg.from_email,
                "article_body": sent_msg.body,
            }
        ])
        rec_tmp = ClaroPBrokerRecord.objects.create(
            rec_id="SIM-FLOW-778",
            recovery_number="SIM-FLOW-778",
            client_raw="BCO BRASIL",
            operator_designation="BL-FLOW-778",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_OTRS_TICKET,
            email_sent_at=timezone.now(),
            legacy_source="simulation",
        )
        body_778 = render_solicitation_email(rec_tmp)["text_body"]
        fake_otrs_body_only.rows[0]["article_body"] = body_778
        loc_body = locate_otrs_ticket_for_record(rec_tmp, otrs_client=fake_otrs_body_only, simulation_mode=False)
        self.assertEqual(loc_body["status"], "located")
        self.assertEqual(loc_body["ticket_number"], "2026122200077702")

        # 6. Aprovação + Registro Claro simulado
        rec.refresh_from_db()
        with patch("aplicativos.claro_pbroker.services.registration_service.build_claro_portal_client", return_value=sim_client):
            reg_resp = self.client.post(
                reverse("claro_pbroker:approve-register", args=[rec.rec_id]),
                {"confirm_register": "yes"},
            )
        self.assertEqual(reg_resp.status_code, 302)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.REGISTERED)
        self.assertEqual(rec.operator_ticket_external, "2026122200077701")
