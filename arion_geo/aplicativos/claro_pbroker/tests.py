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
                "designacao_operadora": "BL000001",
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
            (ClaroPBrokerProject.BB, "bb", "PROJETO BANCO DO BRASIL", "BANCO DO BRASIL", 'alt="BB"', "#f7c70f"),
            (ClaroPBrokerProject.CAIXA, "caixa", "PROJETO CAIXA ECONÔMICA FEDERAL", "CAIXA ECONÔMICA FEDERAL", 'alt="CEF"', "#005ca9"),
            (ClaroPBrokerProject.CORREIOS, "correios", "PROJETO CORREIOS (ECT)", "CORREIOS (ECT)", 'alt="ECT"', "#ffcc00"),
            (ClaroPBrokerProject.CARREFOUR, "carrefour", "PROJETO CARREFOUR", "CARREFOUR", 'alt="CRF"', "#003087"),
            (ClaroPBrokerProject.DIVERSOS, "diversos", "PROJETO DIVERSOS / TRIAGEM", "DIVERSOS / TRIAGEM", ">AR</span>", "#6b7280"),
        )
        for pcode, slug, header_title, subject_proj, logo_marker, accent_color in cases:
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
            self.assertIn(accent_color, html)
            self.assertIn(header_title, html)
            self.assertIn(logo_marker, html)
            self.assertIn("Solicitação de tratativa", html)
            self.assertIn("REC ID", html)
            self.assertIn("LINK / BL DADOS", html)
            self.assertIn("CHAMADO ARION", html)
            self.assertIn("Sem chamado registrado", html)
            self.assertIn("STATUS INTERFACE", html)
            self.assertIn("DATA NO PORTAL (CLARO)", html)
            self.assertIn("SINTOMA EXTRAÍDO", html)
            self.assertIn("Ver no portal Claro", html)
            self.assertIn("Gerado automaticamente &middot; ARION OPS", html)
            self.assertIn("Pedro Cavalcanti", html)
            self.assertIn('href="https://pedrocavalcanti.dev/"', html)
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
            operator_designation="BL0001001",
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
                "designacao_operadora": "BL000777",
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
        self.assertContains(detail_resp, "REC: SIM-FLOW-777 - BL: BL000777")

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


class ClaroPBrokerRealActivationHardeningTests(TestCase):
    def setUp(self):
        from .services.config_service import effective_claro_pbroker_config

        User = get_user_model()
        self.admin = User.objects.create_superuser(username="pbroker-real-admin", email="admin@arion.test", password="SafePassword!99")
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        self.integration.username = "noc2arion@grupoarion.com.br"
        self.integration.secret_ciphertext = "encrypted-test"
        self.integration.config = {
            **effective_claro_pbroker_config(self.integration),
            "simulation_mode": False,
            "allow_real_external": True,
            "operation_mode": "manual",
            "email_provider": "brevo_smtp",
            "email_from": "",
        }
        self.integration.save()
        ClaroPBrokerEmailConfig.objects.all().update(
            recipients="atendimento@grupoarion.com.br",
            cc="nocatacado@grupoarion.com.br",
            active=True,
            auto_send_enabled=False,
        )

    def test_pre_send_reconcile_blocks_duplicate_email_when_otrs_ticket_exists(self):
        from aplicativos.integracoes.models import ExternalAPIIntegration
        ExternalAPIIntegration.objects.create(
            provider=ExternalAPIIntegration.Provider.BREVO,
            name="Brevo",
            smtp_secret_ciphertext="test-smtp-cipher",
            config={"smtp_login": "relay@smtp-brevo.com", "sender_email": "otrs.arionbroker@gmail.com"},
        )
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="2026991001",
            recovery_number="2026991001",
            client_raw="BCO BRASIL",
            claro_designation="SPO-REAL-1",
            operator_designation="BL000991001",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        fake_portal = SimulatedClaroPortalClient(fixtures=[{
            "num_recup": "2026991001",
            "chamado_operadora": "",
        }])
        fake_otrs = FakeOTRSClient([{
            "ticket_id": 88001,
            "ticket_number": "2026122300088001",
            "title": "[BANCO DO BRASIL] - SOLICITAÇÃO DE TRATATIVA - REC: 2026991001 - BL: BL000991001",
            "queue_name": "NOC - ATACADO",
            "state_name": "open",
            "create_time": timezone.now(),
            "article_subject": "REC: 2026991001",
            "article_from": "arion@grupoarion.com.br",
            "article_body": "Rec ID 2026991001 BL000991001",
        }])
        mail.outbox.clear()
        res = dispatch_solicitation_email(
            rec,
            integration=self.integration,
            actor=self.admin,
            portal_client=fake_portal,
            otrs_client=fake_otrs,
            connection_override=mail.get_connection("django.core.mail.backends.locmem.EmailBackend"),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "already_exists_otrs")
        self.assertEqual(len(mail.outbox), 0)
        rec.refresh_from_db()
        self.assertEqual(rec.otrs_ticket_number, "2026122300088001")
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_CLARO_REGISTRATION)
        self.assertIsNone(rec.email_operation_key)

    def test_pre_send_reconcile_blocks_duplicate_email_when_claro_already_registered(self):
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="2026991002",
            recovery_number="2026991002",
            client_raw="ECT",
            claro_designation="RJO-REAL-2",
            operator_designation="BL000991002",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        fake_portal = SimulatedClaroPortalClient(fixtures=[{
            "num_recup": "2026991002",
            "chamado_operadora": "2026122300099999",
        }])
        mail.outbox.clear()
        res = dispatch_solicitation_email(
            rec,
            integration=self.integration,
            actor=self.admin,
            portal_client=fake_portal,
            otrs_client=FakeOTRSClient([]),
            connection_override=mail.get_connection("django.core.mail.backends.locmem.EmailBackend"),
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "already_registered_origin")
        self.assertEqual(len(mail.outbox), 0)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.REGISTERED)
        self.assertEqual(rec.operator_ticket_external, "2026122300099999")

    def test_homologation_email_blocks_operational_mailbox_and_sends_to_controlled_box(self):
        from aplicativos.integracoes.models import ExternalAPIIntegration
        from .services.email_service import send_homologation_email

        ExternalAPIIntegration.objects.create(
            provider=ExternalAPIIntegration.Provider.BREVO,
            name="Brevo",
            smtp_secret_ciphertext="test-smtp-cipher",
            config={"smtp_login": "relay@smtp-brevo.com", "sender_email": "otrs.arionbroker@gmail.com"},
        )
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="2026991003",
            recovery_number="2026991003",
            client_raw="BCO BRASIL",
            claro_designation="SPO-REAL-3",
            operator_designation="BL-REAL-3",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        # Blocked operational mailbox
        blocked = send_homologation_email(rec, test_recipient="atendimento@grupoarion.com.br", actor=self.admin)
        self.assertFalse(blocked["ok"])
        self.assertIn("operacional", blocked["message"])

        # Allowed controlled test mailbox without altering REC state
        mail.outbox.clear()
        with patch("aplicativos.claro_pbroker.services.email_service.decrypt_external_api_smtp_secret", return_value="smtp-pass"):
            sent = send_homologation_email(
                rec,
                test_recipient="pedro.homolog@example.com",
                actor=self.admin,
                connection_override=mail.get_connection("django.core.mail.backends.locmem.EmailBackend"),
            )
        self.assertTrue(sent["ok"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith("[HOMOLOGAÇÃO ARION OPS]"))
        self.assertEqual(mail.outbox[0].to, ["pedro.homolog@example.com"])
        self.assertEqual(mail.outbox[0].cc, [])
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_CONFIRMATION)
        self.assertIsNone(rec.email_sent_at)
        self.assertIsNone(rec.email_operation_key)

    def test_simulated_records_hidden_by_default_in_real_mode_and_visible_via_filter(self):
        ClaroPBrokerRecord.objects.create(
            rec_id="SIM-ARCHIVED-1",
            recovery_number="SIM-ARCHIVED-1",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            legacy_source="simulation",
            claro_payload_meta={"simulated": True},
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        ClaroPBrokerRecord.objects.create(
            rec_id="2026991009",
            recovery_number="2026991009",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        self.client.force_login(self.admin)
        resp_default = self.client.get(reverse("claro_pbroker:index"))
        self.assertEqual(resp_default.status_code, 200)
        self.assertContains(resp_default, "2026991009")
        self.assertNotContains(resp_default, "SIM-ARCHIVED-1")

        resp_sim = self.client.get(reverse("claro_pbroker:index") + "?origin=simulated")
        self.assertEqual(resp_sim.status_code, 200)
        self.assertContains(resp_sim, "SIM-ARCHIVED-1")
        self.assertNotContains(resp_sim, "2026991009")

    def test_read_only_real_collection_allowed_while_real_writes_remain_locked(self):
        client = ClaroPortalClient(
            username="u",
            password="p",
            allow_real_external=False,
            allow_real_read=True,
        )
        # Read guard passes; write guard raises ClaroPBrokerDisabledError
        client._guard_external_access(write=False)
        with self.assertRaises(ClaroPBrokerDisabledError):
            client._guard_external_access(write=True)

    def test_otrs_locator_matches_manual_ci_title_pattern_with_exact_bl(self):
        from .services.otrs_locator import evaluate_otrs_candidates

        cands = evaluate_otrs_candidates(
            [
                {
                    "ticket_id": 105905,
                    "ticket_number": "2026122336000141",
                    "title": "Não Geográficos (Urbanos) - CLARO S.A. - RESTAURAÇÃO - INTERNET - PROJETO DIVERSOS - BL300000097058 - CI: 823509",
                    "queue_name": "NOC - ATACADO",
                    "state_name": "open",
                    "create_time": timezone.now(),
                    "article_subject": "ABERTURA DE CHAMADO",
                    "article_from": "nocatacado@grupoarion.com.br",
                    "article_body": "823509 BL300000097058",
                },
                {
                    "ticket_id": 105111,
                    "ticket_number": "2026121736000509",
                    "title": "Projeto BB - CLARO S.A. - BD100000096561 - CI: 80925",
                    "queue_name": "NOC - ATACADO",
                    "state_name": "open",
                    "create_time": timezone.now(),
                    "article_subject": "abertura",
                    "article_from": "noc@claro.com.br",
                    "article_body": "unrelated",
                },
            ],
            rec_id="823509",
            bl_dados="BL300000097058",
            sender_hint="arion",
        )
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0].ticket_number, "2026122336000141")
        self.assertTrue(cands[0].bl_match)


class ClaroPBrokerAutomationAndEligibilityTests(TestCase):
    """Tests for designation eligibility, table-based email template, sender identity,
    full automatic operation, ARION OPS automation responsible, and fail-closed pre-checks.
    """

    def setUp(self):
        bootstrap_access()
        self.admin = User.objects.create_superuser(
            username="pbroker_auto_admin",
            email="auto-admin@arion.example",
            password="StrongPassword!123",
            first_name="Pedro",
            last_name="Cavalcanti",
        )
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        cfg = dict(self.integration.config)
        cfg.update({
            "simulation_mode": True,
            "allow_real_external": False,
            "operation_mode": "automatic",
            "email_provider": "brevo_smtp",
            "max_retries": 3,
            "otrs_window_minutes": 30,
        })
        self.integration.config = cfg
        self.integration.save()
        ensure_default_aliases_and_email_configs()
        ClaroPBrokerEmailConfig.objects.filter(project_code=ClaroPBrokerProject.CORREIOS).update(
            recipients="atendimento@grupoarion.com.br",
            cc="nocatacado@grupoarion.com.br",
            active=True,
            auto_send_enabled=True,
        )
        ClaroPBrokerEmailConfig.objects.filter(project_code=ClaroPBrokerProject.BB).update(
            recipients="atendimento@grupoarion.com.br",
            cc="nocatacado@grupoarion.com.br",
            active=True,
            auto_send_enabled=False,
        )

    def _make_item(self, rec_id: str, op_desig: str, *, cliente: str = "ECT", chamado: str = ""):
        return {
            "num_recup": rec_id,
            "designacao": f"SAI/IP/{rec_id[-5:]}",
            "designacao_operadora": op_desig,
            "cliente": cliente,
            "host_interface_status": "down",
            "status": "A",
            "sintoma": "LINK WAN INDISPONIVEL OPERANDO PELA CONTINGENCIA",
            "data_abertura": "2026-12-23 10:00:00",
            "dh_registro_operadora": "2026-12-23 10:01:00",
            "atualizacao": "2026-12-23 10:02:00",
            "chamado_operadora": chamado,
            "iten_rec": 1,
            "operador": "Arion Broker",
            "cf_tm": "CF01",
        }

    def test_designation_eligibility_valid_and_invalid_patterns(self):
        from .services.eligibility import evaluate_designation_eligibility

        for raw, expected_pat in (
            ("BL300000097058", "BL"),
            ("  bl302131  ", "BL"),
            ("BD21313", "BD"),
            ("bd0001393", "BD"),
            ("CLARO.SP.BLIVR000608", "CLARO_UF"),
            ("  claro.al.blivr000699 ", "CLARO_UF"),
        ):
            res = evaluate_designation_eligibility(raw, check_cmdb=False)
            self.assertTrue(res.eligible, f"Expected eligible for {raw!r}, got {res}")
            self.assertEqual(res.matched_pattern, expected_pat)

        for raw in (
            "ARIONF1073",
            "ARIONN222",
            "ARION222",
            "  arionf1073  ",
            "",
            "   ",
            "SPO/IP/71769",
            "CLARO.XX.BLIVR000608",
            "BL302131 EXTRA",
            "XXBL302131",
            "BD",
            "N/A",
        ):
            res = evaluate_designation_eligibility(raw, check_cmdb=False)
            self.assertFalse(res.eligible, f"Expected ineligible for {raw!r}, got {res}")
            self.assertTrue(res.reason)

    def test_cmdb_correlation_unique_vs_ambiguous_vs_not_found(self):
        from aplicativos.integracoes.models import CMDBLinkMirror
        from .services.eligibility import evaluate_designation_eligibility

        CMDBLinkMirror.objects.create(
            source_config_item_id=99001,
            source_number="CI-99001",
            name="Link Unico",
            designation="BL300000097058",
            operator_designation="SAI/IP/00003",
            business_project="Correios",
            is_present_in_source=True,
        )
        CMDBLinkMirror.objects.create(
            source_config_item_id=99002,
            source_number="CI-99002",
            name="Link Dup A",
            designation="BL50000080011",
            operator_designation="SPO/IP/11111",
            business_project="Bradesco",
            is_present_in_source=True,
        )
        CMDBLinkMirror.objects.create(
            source_config_item_id=99003,
            source_number="CI-99003",
            name="Link Dup B",
            designation="BL50000080011",
            operator_designation="SPO/IP/22222",
            business_project="Bradesco",
            is_present_in_source=True,
        )

        matched = evaluate_designation_eligibility("BL300000097058", check_cmdb=True)
        self.assertTrue(matched.eligible)
        self.assertEqual(matched.cmdb_status, "matched")
        self.assertFalse(matched.requires_human_review)
        self.assertEqual(matched.cmdb_link["source_number"], "CI-99001")

        ambiguous = evaluate_designation_eligibility("BL50000080011", check_cmdb=True)
        self.assertTrue(ambiguous.eligible)
        self.assertEqual(ambiguous.cmdb_status, "ambiguous")
        self.assertTrue(ambiguous.requires_human_review)

        missing = evaluate_designation_eligibility("BL999999999999", check_cmdb=True)
        self.assertTrue(missing.eligible)
        self.assertEqual(missing.cmdb_status, "not_found")
        self.assertTrue(missing.requires_human_review)

        # Ineligible collection should transition to BLOCKED_DESIGNATION, while missing CMDB routes to AWAITING_CONFIRMATION
        client = SimulatedClaroPortalClient(fixtures=[
            self._make_item("823789", "ARIONF1073", cliente="ECT"),
            self._make_item("823790", "BL999999999999", cliente="ECT"),
            self._make_item("823791", "BL300000097058", cliente="ECT"),
        ])
        res = persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        self.assertEqual(res["created"], 3)
        self.assertEqual(res["blocked"], 1)

        rec_blocked = ClaroPBrokerRecord.objects.get(rec_id="823789")
        self.assertEqual(rec_blocked.state, ClaroPBrokerState.BLOCKED_DESIGNATION)
        self.assertEqual(rec_blocked.last_error_code, "designation_ineligible")

        rec_review = ClaroPBrokerRecord.objects.get(rec_id="823790")
        self.assertEqual(rec_review.state, ClaroPBrokerState.AWAITING_CONFIRMATION)

        rec_auto = ClaroPBrokerRecord.objects.get(rec_id="823791")
        self.assertEqual(rec_auto.state, ClaroPBrokerState.AWAITING_SEND)

    def test_ineligible_designation_blocked_across_all_backend_paths_and_views(self):
        client = SimulatedClaroPortalClient(fixtures=[self._make_item("823789", "ARIONF1073", cliente="ECT")])
        persist_collected_recs(client.list_recs(), portal_client=client, integration=self.integration)
        rec = ClaroPBrokerRecord.objects.get(rec_id="823789")
        self.assertEqual(rec.state, ClaroPBrokerState.BLOCKED_DESIGNATION)

        # 1. Direct email dispatch blocked
        mail.outbox.clear()
        send_res = dispatch_solicitation_email(rec, integration=self.integration, origin=ClaroPBrokerOrigin.MANUAL, actor=self.admin)
        self.assertFalse(send_res["ok"])
        self.assertEqual(send_res["status"], "blocked_ineligible_designation")
        self.assertEqual(len(mail.outbox), 0)

        # 2. Direct Claro registration blocked even if ticket number forced manually in DB
        ClaroPBrokerRecord.objects.filter(pk=rec.pk).update(otrs_ticket_number="2026122399999999")
        rec.refresh_from_db()
        reg_res = register_ticket_on_claro(rec, portal_client=client, integration=self.integration, actor=self.admin)
        self.assertFalse(reg_res["ok"])
        self.assertEqual(reg_res["status"], "blocked_ineligible_designation")

        # 3. Views (approve_and_send, batch_action, request_reprocess, set_manual_ticket) all block!
        self.client.force_login(self.admin)
        self.client.post(reverse("claro_pbroker:approve-send", args=[rec.rec_id]), {"confirm_send": "yes"})
        self.client.post(reverse("claro_pbroker:batch-action"), {"batch_action": "approve_send", "rec_ids": [rec.rec_id]})
        self.client.post(reverse("claro_pbroker:reprocess", args=[rec.rec_id]))
        self.client.post(reverse("claro_pbroker:set-ticket", args=[rec.rec_id]), {"ticket_number": "2026122311111111"})
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.BLOCKED_DESIGNATION)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(ClaroPBrokerJobRequest.objects.filter(target_record=rec).count(), 0)

        # 4. Panel and detail clearly display BLOCKED_DESIGNATION
        resp_idx = self.client.get(reverse("claro_pbroker:index") + "?origin=all")
        self.assertContains(resp_idx, "Designação fora do padrão")
        self.assertContains(resp_idx, "ARIONF1073")
        resp_det = self.client.get(reverse("claro_pbroker:detail", args=[rec.rec_id]))
        self.assertContains(resp_det, "Designação fora do padrão")
        self.assertContains(resp_det, "Disparos automáticos bloqueados")

    def test_sender_identity_is_claro_pbroker_never_qualidade(self):
        from aplicativos.integracoes.models import ExternalAPIIntegration
        from django.core.mail import get_connection
        from .services.email_service import CLARO_PBROKER_SENDER_NAME, send_homologation_email

        ExternalAPIIntegration.objects.create(
            provider=ExternalAPIIntegration.Provider.BREVO,
            name="Brevo",
            enabled=True,
            smtp_secret_ciphertext="test-smtp-cipher",
            config={
                "send_method": "smtp",
                "smtp_login": "smtp-user@smtp-brevo.com",
                "sender_name": "ARION OPS - Qualidade",
                "sender_email": "otrs.arionbroker@gmail.com",
            },
        )
        with patch("aplicativos.claro_pbroker.services.email_service.decrypt_external_api_smtp_secret", return_value="xsmtpsib-dummy"):
            rec = ClaroPBrokerRecord.objects.create(
                rec_id="824100",
                recovery_number="824100",
                client_raw="ECT",
                claro_designation="SAI/IP/00003",
                operator_designation="BL30000079294",
                project_code=ClaroPBrokerProject.CORREIOS,
                canonical_project="Correios",
                state=ClaroPBrokerState.AWAITING_SEND,
            )

            # Homologation email via Brevo SMTP must use ARION OPS - Claro PBroker, never Qualidade
            locmem = get_connection("django.core.mail.backends.locmem.EmailBackend")
            mail.outbox.clear()
            homolog_res = send_homologation_email(
                rec,
                test_recipient="homolog-tester@empresa.example",
                actor=self.admin,
                connection_override=locmem,
            )
            self.assertTrue(homolog_res["ok"], homolog_res)
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[0].from_email, f"{CLARO_PBROKER_SENDER_NAME} <otrs.arionbroker@gmail.com>")
            self.assertNotIn("Qualidade", mail.outbox[0].from_email)

            # Real operational dispatch via Brevo SMTP also uses ARION OPS - Claro PBroker
            cfg = dict(self.integration.config)
            cfg.update({"simulation_mode": False, "allow_real_external": True, "email_provider": "brevo_smtp"})
            self.integration.config = cfg
            self.integration.save()

            fake_portal = SimulatedClaroPortalClient(fixtures=[self._make_item("824100", "BL30000079294")])
            fake_otrs = FakeOTRSClient([])
            mail.outbox.clear()
            op_res = dispatch_solicitation_email(
                rec,
                integration=self.integration,
                origin=ClaroPBrokerOrigin.AUTOMATIC,
                connection_override=locmem,
                portal_client=fake_portal,
                otrs_client=fake_otrs,
            )
            self.assertTrue(op_res["ok"], op_res)
            self.assertEqual(len(mail.outbox), 1)
            self.assertEqual(mail.outbox[0].from_email, f"{CLARO_PBROKER_SENDER_NAME} <otrs.arionbroker@gmail.com>")
            self.assertNotIn("Qualidade", mail.outbox[0].from_email)

    def test_restored_table_based_email_template_inline_css_and_xss_escape(self):
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="638422",
            recovery_number="638422",
            client_raw="ECT",
            claro_designation="SAI/IP/00003",
            operator_designation="BL30000079294",
            interface_status="down",
            symptom="<script>alert(1)</script> LINK WAN INDISPONIVEL",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            state=ClaroPBrokerState.AWAITING_SEND,
        )
        rendered = render_solicitation_email(rec)
        html = rendered["html_body"]
        self.assertIn("<table", html)
        self.assertNotIn("display: grid", html)
        self.assertNotIn("display: flex", html)
        self.assertNotIn("var(--", html)
        self.assertIn("PROJETO CORREIOS (ECT)", html)
        self.assertIn("Ver no portal Claro", html)
        self.assertIn("Gerado automaticamente &middot; ARION OPS", html)
        self.assertIn("https://pedrocavalcanti.dev/", html)
        self.assertIn("Pedro Cavalcanti", html)
        self.assertIn("PC", html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertLess(len(html.encode("utf-8")), 90000)

    def test_pre_send_reconcile_is_fail_closed_on_claro_and_otrs_failures(self):
        from aplicativos.integracoes.models import ExternalAPIIntegration
        from django.core.mail import get_connection

        ExternalAPIIntegration.objects.create(
            provider=ExternalAPIIntegration.Provider.BREVO,
            name="Brevo",
            enabled=True,
            smtp_secret_ciphertext="test-smtp-cipher",
            config={
                "send_method": "smtp",
                "smtp_login": "smtp-user@smtp-brevo.com",
                "sender_email": "otrs.arionbroker@gmail.com",
            },
        )
        cfg = dict(self.integration.config)
        cfg.update({"simulation_mode": False, "allow_real_external": True, "email_provider": "brevo_smtp"})
        self.integration.config = cfg
        self.integration.save()

        class FailingPortalClient(SimulatedClaroPortalClient):
            def get_rec_detail(self, rec_id: str):
                raise ClaroPBrokerUnavailableError("Portal Claro indisponível no pré-check.")

        class FailingOTRSClient:
            def find_pbroker_tickets(self, *, rec_id, since, until, limit=25):
                raise RuntimeError("ServiceUp OTRS timeout")

        with patch("aplicativos.claro_pbroker.services.email_service.decrypt_external_api_smtp_secret", return_value="xsmtpsib-dummy"):
            rec1 = ClaroPBrokerRecord.objects.create(
                rec_id="824201",
                recovery_number="824201",
                client_raw="ECT",
                claro_designation="SAI/IP/00201",
                operator_designation="BL30000080201",
                project_code=ClaroPBrokerProject.CORREIOS,
                canonical_project="Correios",
                state=ClaroPBrokerState.AWAITING_SEND,
            )
            locmem = get_connection("django.core.mail.backends.locmem.EmailBackend")
            mail.outbox.clear()
            res_claro = dispatch_solicitation_email(
                rec1,
                integration=self.integration,
                connection_override=locmem,
                portal_client=FailingPortalClient(),
                otrs_client=FakeOTRSClient([]),
            )
            self.assertFalse(res_claro["ok"])
            self.assertEqual(res_claro["status"], "pre_send_origin_unavailable")
            self.assertEqual(len(mail.outbox), 0)
            rec1.refresh_from_db()
            self.assertIsNone(rec1.email_operation_key)
            self.assertEqual(rec1.state, ClaroPBrokerState.RECOVERABLE_FAILURE)

            rec2 = ClaroPBrokerRecord.objects.create(
                rec_id="824202",
                recovery_number="824202",
                client_raw="ECT",
                claro_designation="SAI/IP/00202",
                operator_designation="BL30000080202",
                project_code=ClaroPBrokerProject.CORREIOS,
                canonical_project="Correios",
                state=ClaroPBrokerState.AWAITING_SEND,
            )
            res_otrs = dispatch_solicitation_email(
                rec2,
                integration=self.integration,
                connection_override=locmem,
                portal_client=SimulatedClaroPortalClient(fixtures=[self._make_item("824202", "BL30000080202")]),
                otrs_client=FailingOTRSClient(),
            )
            self.assertFalse(res_otrs["ok"])
            self.assertEqual(res_otrs["status"], "pre_send_otrs_unavailable")
            self.assertEqual(len(mail.outbox), 0)
            rec2.refresh_from_db()
            self.assertIsNone(rec2.email_operation_key)
            self.assertEqual(rec2.state, ClaroPBrokerState.RECOVERABLE_FAILURE)

    def test_full_automatic_cycle_sets_arion_ops_responsible_and_respects_project_flag(self):
        users_before = User.objects.count()
        portal = SimulatedClaroPortalClient(fixtures=[
            self._make_item("824301", "BL30000080301", cliente="ECT"),       # auto_send_enabled=True
            self._make_item("824302", "BL30000080302", cliente="BCO BRASIL"),  # auto_send_enabled=False
            self._make_item("824303", "ARIONN222", cliente="ECT"),           # blocked designation
        ])
        fake_otrs = FakeOTRSClient([
            {
                "ticket_id": 88301,
                "ticket_number": "2026122300088301",
                "title": "[CORREIOS (ECT)] - SOLICITAÇÃO DE TRATATIVA - REC: 824301 - BL: BL30000080301",
                "queue_name": "NOC - ATACADO",
                "state_name": "new",
                "create_time": timezone.now(),
                "article_from": "otrs.arionbroker@gmail.com",
                "article_body": "REC: 824301 BL: BL30000080301",
            }
        ])
        summary = run_claro_pbroker_cycle(portal_client=portal, otrs_client=fake_otrs, force=True)
        self.assertEqual(summary["collected_created"], 3)
        self.assertEqual(summary["collected_blocked"], 1)
        self.assertEqual(summary["emails_sent"], 1)
        self.assertEqual(summary["otrs_located"], 1)
        self.assertEqual(summary["claro_registered"], 1)

        # No fictitious auth_user created for automation
        self.assertEqual(User.objects.count(), users_before)

        rec_auto = ClaroPBrokerRecord.objects.get(rec_id="824301")
        self.assertEqual(rec_auto.state, ClaroPBrokerState.REGISTERED)
        self.assertIsNone(rec_auto.owner)
        self.assertTrue(rec_auto.is_automated_responsible)
        self.assertEqual(rec_auto.responsible_display, "ARION OPS — Automação")
        self.assertEqual(rec_auto.sent_by_label, "ARION OPS — Automação")
        self.assertEqual(rec_auto.collected_by_label, "ARION OPS — Automação")
        self.assertTrue(rec_auto.events.filter(action="REGISTERED_SIMULATED", actor_label="ARION OPS — Automação").exists())

        # Project with auto_send_enabled=False stays in AWAITING_CONFIRMATION
        rec_bb = ClaroPBrokerRecord.objects.get(rec_id="824302")
        self.assertEqual(rec_bb.state, ClaroPBrokerState.AWAITING_CONFIRMATION)

        # Ineligible designation stays BLOCKED_DESIGNATION
        rec_inv = ClaroPBrokerRecord.objects.get(rec_id="824303")
        self.assertEqual(rec_inv.state, ClaroPBrokerState.BLOCKED_DESIGNATION)

        # Panel shows ARION OPS (Automação) and switches to human name when human assumes ownership
        self.client.force_login(self.admin)
        resp_before = self.client.get(reverse("claro_pbroker:detail", args=[rec_auto.rec_id]))
        self.assertContains(resp_before, "ARION OPS")
        self.assertContains(resp_before, "Automação")

        self.client.post(reverse("claro_pbroker:assign-owner", args=[rec_auto.rec_id]))
        rec_auto.refresh_from_db()
        self.assertEqual(rec_auto.owner, self.admin)
        self.assertFalse(rec_auto.is_automated_responsible)
        self.assertEqual(rec_auto.responsible_display, "Pedro Cavalcanti")


class ClaroPBrokerTemporalCorrelationTests(TestCase):
    """Focused tests for strict temporal OTRS correlation, UTC normalization,
    America/Sao_Paulo presentation, unequivocal matching, and no auto-resend on timeout.
    """

    def setUp(self):
        bootstrap_access()
        self.admin = User.objects.create_superuser(
            username="pbroker_temporal_admin",
            email="temporal@arion.example",
            password="StrongPassword!123",
        )
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        cfg = dict(self.integration.config)
        cfg.update({
            "simulation_mode": True,
            "allow_real_external": False,
            "operation_mode": "automatic",
            "otrs_window_minutes": 30,
        })
        self.integration.config = cfg
        self.integration.save()
        ensure_default_aliases_and_email_configs()
        ClaroPBrokerEmailConfig.objects.filter(project_code=ClaroPBrokerProject.CORREIOS).update(
            recipients="atendimento@grupoarion.com.br",
            cc="nocatacado@grupoarion.com.br",
            active=True,
            auto_send_enabled=True,
        )

    def test_utc_normalization_and_america_sao_paulo_presentation(self):
        from datetime import datetime, timezone as dt_timezone
        from .clients.claro_portal import parse_portal_datetime
        from .services.otrs_locator import format_datetime_sp, normalize_datetime_utc

        # Naive Claro/OTRS timestamp (Brasília 10:15:00) normalizes to UTC 13:15:00+00:00
        dt_portal = parse_portal_datetime("2026-12-23 10:15:00")
        self.assertEqual(dt_portal.tzinfo, dt_timezone.utc)
        self.assertEqual(dt_portal, datetime(2026, 12, 23, 13, 15, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(format_datetime_sp(dt_portal), "23/12/2026 10:15:00")

        dt_otrs = normalize_datetime_utc("2026-12-23 10:20:30")
        self.assertEqual(dt_otrs, datetime(2026, 12, 23, 13, 20, 30, tzinfo=dt_timezone.utc))
        self.assertEqual(format_datetime_sp(dt_otrs), "23/12/2026 10:20:30")

    def test_post_send_window_rejects_old_ticket_and_confirms_unequivocal_in_window(self):
        from datetime import datetime, timezone as dt_timezone
        from .services.otrs_locator import compute_post_send_window

        sent_utc = datetime(2026, 12, 23, 14, 0, 0, tzinfo=dt_timezone.utc)
        now_utc = datetime(2026, 12, 23, 14, 5, 0, tzinfo=dt_timezone.utc)
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="825001",
            recovery_number="825001",
            client_raw="ECT",
            claro_designation="SAI/IP/00501",
            operator_designation="BL300000825001",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            state=ClaroPBrokerState.AWAITING_OTRS_TICKET,
            portal_opened_at=datetime(2026, 12, 23, 13, 30, 0, tzinfo=dt_timezone.utc),
            email_sent_at=sent_utc,
            email_operation_key="PBK-825001-UNIQUEOP01",
        )
        since_utc, until_utc, deadline_utc = compute_post_send_window(rec, window_minutes=30, now=now_utc)
        self.assertEqual(since_utc, datetime(2026, 12, 23, 13, 58, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(deadline_utc, datetime(2026, 12, 23, 14, 30, 0, tzinfo=dt_timezone.utc))
        self.assertLessEqual(until_utc, deadline_utc + timedelta(minutes=2))

        # Ticket created 15 minutes BEFORE email send (outside clock skew tolerance) MUST NOT auto-link!
        old_otrs = FakeOTRSClient([{
            "ticket_id": 70001,
            "ticket_number": "2026122300070001",
            "title": "[CORREIOS (ECT)] - SOLICITAÇÃO DE TRATATIVA - REC: 825001 - BL: BL300000825001",
            "queue_name": "NOC - ATACADO",
            "state_name": "open",
            "create_time": datetime(2026, 12, 23, 13, 45, 0, tzinfo=dt_timezone.utc),
            "article_body": "REC: 825001 BL: BL300000825001",
        }])
        res_old = locate_otrs_ticket_for_record(rec, otrs_client=old_otrs, simulation_mode=False, now=now_utc)
        self.assertEqual(res_old["status"], "unconfirmed")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.otrs_ticket_number, "")

        # Reset state and provide ticket inside window matching unique operation_id -> unequivocal!
        rec.state = ClaroPBrokerState.AWAITING_OTRS_TICKET
        rec.save(update_fields=("state",))
        opened_otrs_utc = datetime(2026, 12, 23, 14, 2, 15, tzinfo=dt_timezone.utc)
        valid_otrs = FakeOTRSClient([{
            "ticket_id": 70002,
            "ticket_number": "2026122300070002",
            "title": "[CORREIOS (ECT)] - SOLICITAÇÃO DE TRATATIVA - REC: 825001 - BL: BL300000825001",
            "queue_name": "NOC - ATACADO",
            "state_name": "new",
            "create_time": opened_otrs_utc,
            "article_body": "Rec ID 825001 BL300000825001 Ref. operacional: PBK-825001-UNIQUEOP01",
        }])
        res_ok = locate_otrs_ticket_for_record(rec, otrs_client=valid_otrs, simulation_mode=False, now=now_utc)
        self.assertEqual(res_ok["status"], "located")
        rec.refresh_from_db()
        self.assertEqual(rec.otrs_ticket_number, "2026122300070002")
        self.assertEqual(rec.otrs_ticket_opened_at, opened_otrs_utc)
        self.assertIsNotNone(rec.otrs_located_at)
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_CLARO_REGISTRATION)

        # UI detail displays OTRS ticket opening time in America/Sao_Paulo (11:02:15)
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("claro_pbroker:detail", args=[rec.rec_id]))
        self.assertContains(resp, "Abertura do Ticket OTRS (Brasília)")
        self.assertContains(resp, "23/12/2026 11:02:15")

    def test_partial_rec_unconfirmed_rec_only_and_bl_divergence_never_auto_link(self):
        from datetime import datetime, timezone as dt_timezone
        from .services.otrs_locator import classify_otrs_candidates

        t0 = datetime(2026, 12, 23, 14, 0, 0, tzinfo=dt_timezone.utc)
        t1 = datetime(2026, 12, 23, 14, 30, 0, tzinfo=dt_timezone.utc)

        # 1. Partial REC match (8250019 != 825001) -> none
        decision, chosen, cands, _ = classify_otrs_candidates(
            [{
                "ticket_id": 1,
                "ticket_number": "2026122300000001",
                "title": "REC: 8250019 - BL300000825001",
                "create_time": t0 + timedelta(minutes=2),
                "article_body": "REC: 8250019 BL300000825001",
            }],
            rec_id="825001",
            bl_dados="BL300000825001",
            since=t0,
            until=t1,
        )
        self.assertEqual(decision, "none")
        self.assertIsNone(chosen)

        # 2. Exact REC only (no BL and no operation_id corroboration) -> divergent_or_unconfirmed
        decision, chosen, cands, _ = classify_otrs_candidates(
            [{
                "ticket_id": 2,
                "ticket_number": "2026122300000002",
                "title": "Tratativa REC: 825001",
                "create_time": t0 + timedelta(minutes=2),
                "article_body": "Apenas mencionou REC: 825001 sem designação",
            }],
            rec_id="825001",
            bl_dados="BL300000825001",
            since=t0,
            until=t1,
        )
        self.assertEqual(decision, "divergent_or_unconfirmed")
        self.assertIsNone(chosen)
        self.assertEqual(len(cands), 1)

        # 3. Exact REC but divergent BL -> bl_conflict=True -> divergent_or_unconfirmed
        decision, chosen, cands, _ = classify_otrs_candidates(
            [{
                "ticket_id": 3,
                "ticket_number": "2026122300000003",
                "title": "REC: 825001 - BL999999999999",
                "create_time": t0 + timedelta(minutes=2),
                "article_body": "REC: 825001 circuito BL999999999999",
            }],
            rec_id="825001",
            bl_dados="BL300000825001",
            since=t0,
            until=t1,
        )
        self.assertEqual(decision, "divergent_or_unconfirmed")
        self.assertIsNone(chosen)
        self.assertTrue(cands[0].bl_conflict)

    def test_multiple_candidates_never_pick_first_or_latest_and_operation_id_disambiguates(self):
        from datetime import datetime, timezone as dt_timezone
        from .services.otrs_locator import classify_otrs_candidates

        t0 = datetime(2026, 12, 23, 14, 0, 0, tzinfo=dt_timezone.utc)
        t1 = datetime(2026, 12, 23, 14, 30, 0, tzinfo=dt_timezone.utc)
        rows = [
            {
                "ticket_id": 10,
                "ticket_number": "2026122300000010",
                "title": "REC: 825002 - BL300000825002",
                "create_time": t0 + timedelta(minutes=1),
                "article_body": "REC: 825002 BL300000825002",
            },
            {
                "ticket_id": 11,
                "ticket_number": "2026122300000011",
                "title": "REC: 825002 - BL300000825002",
                "create_time": t0 + timedelta(minutes=3),
                "article_body": "REC: 825002 BL300000825002 Ref. operacional: PBK-825002-OPXYZ",
            },
        ]
        # Without operation_id -> ambiguous (never picks first or latest!)
        dec_amb, chosen_amb, _, _ = classify_otrs_candidates(
            rows, rec_id="825002", bl_dados="BL300000825002", since=t0, until=t1,
        )
        self.assertEqual(dec_amb, "ambiguous")
        self.assertIsNone(chosen_amb)

        # With unique operation_id matching ticket 11 -> unequivocal!
        dec_ok, chosen_ok, _, _ = classify_otrs_candidates(
            rows,
            rec_id="825002",
            bl_dados="BL300000825002",
            operation_id="PBK-825002-OPXYZ",
            since=t0,
            until=t1,
        )
        self.assertEqual(dec_ok, "unequivocal")
        self.assertIsNotNone(chosen_ok)
        self.assertEqual(chosen_ok.ticket_number, "2026122300000011")

    def test_pre_send_reconcile_uses_portal_opened_window_and_registration_requires_unequivocal(self):
        from datetime import datetime, timezone as dt_timezone
        from .services.otrs_locator import compute_pre_send_window

        opened_utc = datetime(2026, 12, 23, 12, 0, 0, tzinfo=dt_timezone.utc)
        now_utc = datetime(2026, 12, 23, 13, 0, 0, tzinfo=dt_timezone.utc)
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="825003",
            recovery_number="825003",
            client_raw="ECT",
            claro_designation="SAI/IP/00503",
            operator_designation="BL300000825003",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            portal_opened_at=opened_utc,
            state=ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
            otrs_ticket_number="2026122300077001",
            otrs_candidates=[
                {"ticket_number": "2026122300077001"},
                {"ticket_number": "2026122300077002"},
            ],
            claro_payload_meta={"otrs_correlation": {"status": "ambiguous", "mode": "post_send"}},
        )
        since_utc, until_utc = compute_pre_send_window(rec, now=now_utc)
        self.assertEqual(since_utc, datetime(2026, 12, 23, 11, 30, 0, tzinfo=dt_timezone.utc))
        self.assertEqual(until_utc, datetime(2026, 12, 23, 13, 2, 0, tzinfo=dt_timezone.utc))

        # Registration MUST block when OTRS correlation is not unequivocal!
        portal = SimulatedClaroPortalClient(fixtures=[{
            "num_recup": "825003",
            "chamado_operadora": "",
        }])
        reg_res = register_ticket_on_claro(rec, portal_client=portal, integration=self.integration)
        self.assertFalse(reg_res["ok"])
        self.assertEqual(reg_res["status"], "correlation_not_unequivocal")
        self.assertEqual(len(portal.submitted_payloads), 0)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)

    def test_expired_otrs_window_never_auto_resends_email(self):
        from datetime import datetime, timezone as dt_timezone

        sent_utc = timezone.now().astimezone(dt_timezone.utc) - timedelta(minutes=45)
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="825004",
            recovery_number="825004",
            client_raw="ECT",
            claro_designation="SAI/IP/00504",
            operator_designation="BL300000825004",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            state=ClaroPBrokerState.AWAITING_OTRS_TICKET,
            email_sent_at=sent_utc,
            email_operation_key="PBK-825004-NOAUTO",
        )
        loc = locate_otrs_ticket_for_record(
            rec,
            otrs_client=FakeOTRSClient([]),
            window_minutes=30,
            simulation_mode=False,
        )
        self.assertEqual(loc["status"], "expired")
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.last_error_code, "otrs_window_expired")
        self.assertEqual(rec.email_operation_key, "PBK-825004-NOAUTO")
        self.assertIsNotNone(rec.email_sent_at)

        # Subsequent worker cycle and direct dispatch MUST NOT auto-resend!
        mail.outbox.clear()
        summary = run_claro_pbroker_cycle(
            portal_client=SimulatedClaroPortalClient(fixtures=[]),
            otrs_client=FakeOTRSClient([]),
            force=True,
        )
        self.assertEqual(summary["emails_sent"], 0)
        resend = dispatch_solicitation_email(rec, integration=self.integration)
        self.assertFalse(resend["ok"])
        self.assertEqual(resend["status"], "duplicate_prevented")
        self.assertEqual(len(mail.outbox), 0)


class ClaroPBrokerFinalCorrectionsTests(TestCase):
    """Focused tests for HTTP 500 payload/unwrap fixes, origin updates, CMDB duplicates, divergence, and clock skew."""

    def setUp(self):
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        cfg = dict(self.integration.config)
        cfg.update({
            "simulation_mode": True,
            "allow_real_external": False,
            "operation_mode": "automatic",
            "require_confirmation_diversos": False,
            "max_retries": 3,
            "otrs_window_minutes": 30,
        })
        self.integration.config = cfg
        self.integration.save()
        ensure_default_aliases_and_email_configs()
        for code in (
            ClaroPBrokerProject.BB,
            ClaroPBrokerProject.CAIXA,
            ClaroPBrokerProject.CORREIOS,
            ClaroPBrokerProject.CARREFOUR,
            ClaroPBrokerProject.DIVERSOS,
        ):
            ClaroPBrokerEmailConfig.objects.filter(project_code=code).update(
                recipients=f"{code.lower()}-fila@empresa.example",
                cc="noc@empresa.example",
                active=True,
                auto_send_enabled=True,
            )

    def test_unwrap_ticket_envelope_and_build_full_spa_payload(self):
        from .clients.claro_portal import (
            PAYLOAD_ALL_FIELDS,
            build_registration_payload,
            unwrap_rec_detail,
        )

        envelope = {
            "ticket": {
                "num_recup": "824266",
                "item_rec": 2,
                "num_bilhete_item_ot": 2,
                "designacao": "PKS/IP/00116",
                "data_abertura": "2026-12-23 12:47:00",
                "dh_previsao": None,
                "dh_registro_operadora": "2026-12-23 12:53:18",
                "nome_cliente": "BCO BRASIL",
                "chamado_operadora": None,
                "operadora": "ARION",
                "cf_tm": "DP/CPE /CM /PST/",
                "acesso_lp_claro": "BD100000101933",
                "designacao_operadora": "BD100000101933",
            },
            "historico_observacoes": [],
        }
        unwrapped = unwrap_rec_detail(envelope)
        self.assertEqual(unwrapped["num_recup"], "824266")
        self.assertEqual(unwrapped["item_rec"], 2)
        self.assertEqual(unwrapped["num_bilhete_item_ot"], 2)

        rec = ClaroPBrokerRecord.objects.create(
            rec_id="824266",
            recovery_number="824266",
            client_raw="BCO BRASIL",
            claro_designation="PKS/IP/00116",
            operator_designation="BD100000101933",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
            otrs_ticket_number="2026122336000301",
        )
        payload = build_registration_payload(
            rec,
            "2026122336000301",
            api_data=envelope,
            operator_name="NOC ARION",
            company="ARION",
        )
        for field in PAYLOAD_ALL_FIELDS:
            self.assertIn(field, payload)
        self.assertEqual(payload["item_rec"], 2)
        self.assertEqual(payload["iten_rec"], 2)
        self.assertEqual(payload["empresa"], "ARION")
        self.assertEqual(payload["empresa_nome"], "ARION")
        self.assertEqual(payload["operador"], "NOC ARION")
        self.assertEqual(payload["data_abertura"], "2026-12-23 12:47:00")
        self.assertEqual(payload["dh_registro_operadora"], "2026-12-23 12:53")
        self.assertEqual(payload["data_retroativa"], "2026-12-23 12:53:18")
        self.assertEqual(payload["lp"], "BD100000101933")
        self.assertEqual(payload["desig"], "PKS/IP/00116")
        self.assertEqual(payload["razao_social"], "BCO BRASIL")
        self.assertEqual(payload["cf_tm"], "DP/CPE /CM /PST/")

    def test_http_500_records_sanitized_diagnostic_and_rereads_before_failing(self):
        import json as _json

        rec = ClaroPBrokerRecord.objects.create(
            rec_id="824266",
            recovery_number="824266",
            client_raw="BCO BRASIL",
            claro_designation="PKS/IP/00116",
            operator_designation="BD100000101933",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
            otrs_ticket_number="2026122336000301",
            claro_payload_meta={"otrs_correlation": {"status": "unequivocal", "mode": "post_send"}},
        )
        calls = []

        def fake_http(*, method, url, payload, headers, timeout):
            calls.append((method, url, payload))
            if method == "GET" and url.endswith("/tickets/824266"):
                return HTTPResponseData(
                    200,
                    _json.dumps({
                        "ticket": {
                            "num_recup": "824266",
                            "item_rec": 2,
                            "num_bilhete_item_ot": 2,
                            "data_abertura": "2026-12-23 12:47:00",
                            "dh_registro_operadora": "2026-12-23 12:53:18",
                            "operadora": "ARION",
                            "nome_cliente": "BCO BRASIL",
                            "designacao": "PKS/IP/00116",
                            "acesso_lp_claro": "BD100000101933",
                            "cf_tm": "DP/CPE /CM /PST/",
                            "chamado_operadora": None,
                        },
                        "historico_observacoes": [],
                    }),
                )
            if method == "POST" and url.endswith("/tickets/edit/"):
                return HTTPResponseData(
                    500,
                    _json.dumps({
                        "message": "SQLSTATE[23000]: Integrity constraint violation Bearer secret_tok_123",
                        "exception": "QueryException",
                    }),
                )
            return HTTPResponseData(200, "{}")

        client = ClaroPortalClient(
            username="user",
            password="pwd",
            http_requester=fake_http,
            login_transport=lambda *a: "tok-test",
            sleep_fn=lambda _: None,
        )
        res = register_ticket_on_claro(rec, portal_client=client, integration=self.integration)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "error")
        # GET pre-check + POST edit + GET defensive re-read
        self.assertEqual([c[0] for c in calls], ["GET", "POST", "GET"])
        post_payload = calls[1][2]
        self.assertEqual(post_payload["item_rec"], 2)
        self.assertEqual(post_payload["iten_rec"], 2)
        self.assertEqual(post_payload["data_retroativa"], "2026-12-23 12:53:18")
        fail_event = rec.events.filter(action="RECOVERABLE_FAILURE").first()
        self.assertIsNotNone(fail_event)
        diag = fail_event.metadata.get("claro_diagnostic", {})
        self.assertEqual(diag.get("http_status"), 500)
        self.assertIn("SQLSTATE", diag.get("api_message", ""))
        self.assertNotIn("secret_tok_123", str(diag))

    def test_pre_check_confirms_existing_ticket_from_ticket_envelope_without_post(self):
        import json as _json

        rec = ClaroPBrokerRecord.objects.create(
            rec_id="824266",
            recovery_number="824266",
            client_raw="BCO BRASIL",
            claro_designation="PKS/IP/00116",
            operator_designation="BD100000101933",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_CLARO_REGISTRATION,
            otrs_ticket_number="2026122336000301",
            claro_payload_meta={"otrs_correlation": {"status": "unequivocal", "mode": "post_send"}},
        )
        post_calls = []

        def fake_http(*, method, url, payload, headers, timeout):
            if method == "POST":
                post_calls.append(url)
            if method == "GET" and url.endswith("/tickets/824266"):
                return HTTPResponseData(
                    200,
                    _json.dumps({
                        "ticket": {
                            "num_recup": "824266",
                            "chamado_operadora": "2026122336000301",
                        },
                        "historico_observacoes": [],
                    }),
                )
            return HTTPResponseData(200, "{}")

        client = ClaroPortalClient(
            username="user",
            password="pwd",
            http_requester=fake_http,
            login_transport=lambda *a: "tok-test",
            sleep_fn=lambda _: None,
        )
        res = register_ticket_on_claro(rec, portal_client=client, integration=self.integration)
        self.assertTrue(res["ok"])
        self.assertEqual(len(post_calls), 0)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.REGISTERED)
        self.assertEqual(rec.registration_origin_kind, "origin_preexisting")

    def test_blocked_rec_updates_when_origin_corrects_designation_and_releases_flow(self):
        from aplicativos.integracoes.models import CMDBLinkMirror, CMDBOperatorMirror

        op = CMDBOperatorMirror.objects.create(source_config_item_id="5001", source_number="OP-5001", name="PROXXIMA")
        CMDBLinkMirror.objects.create(
            source_config_item_id="3493",
            source_number="36131003581",
            name="FUST - CLARO.RN.BLIVR001073",
            business_project="Fust",
            designation="CLARO.RN.BLIVR001073",
            operator=op,
            deployment_state="Operacional",
            deployment_state_type="productive",
            is_present_in_source=True,
        )
        # Switch integration to real-like mode (simulation_mode=False) to verify simulated-send cleanup
        cfg = dict(self.integration.config)
        cfg["simulation_mode"] = False
        self.integration.config = cfg
        self.integration.save()

        rec = ClaroPBrokerRecord.objects.create(
            rec_id="823789",
            recovery_number="823789",
            client_raw="MDCOMUNICACOES",
            claro_designation="CAY/IP/00126",
            operator_designation="ARIONF1073",
            project_code=ClaroPBrokerProject.DIVERSOS,
            canonical_project="Diversos",
            state=ClaroPBrokerState.BLOCKED_DESIGNATION,
            email_sent_at=timezone.now() - timedelta(minutes=30),
            email_operation_key="PBK-823789-SIMOLD",
            last_error="Designação 'ARIONF1073' fora do padrão.",
            last_error_code="designation_ineligible",
        )
        ClaroPBrokerEmailDispatch.objects.create(
            record=rec,
            operation_id="PBK-823789-SIMOLD",
            subject="[DIVERSOS] - REC: 823789",
            provider_mode=ClaroPBrokerEmailDispatch.ProviderMode.SIMULATED,
            status=ClaroPBrokerEmailDispatch.Status.SIMULATED,
        )

        raw_updated = [{
            "num_recup": "823789",
            "designacao": "CAY/IP/00126",
            "designacao_operadora": "CLARO.RN.BLIVR001073",
            "acesso_lp_claro": "CLARO.RN.BLIVR001073",
            "cliente": "MDCOMUNICACOES",
            "operadora": "ARION",
            "item_rec": 2,
            "chamado_operadora": None,
            "data_abertura": "2026-12-23 10:37:00",
            "dh_registro_operadora": "2026-12-23 11:03:37",
        }]
        fake_otrs = FakeOTRSClient([])
        res = persist_collected_recs(raw_updated, otrs_client=fake_otrs, integration=self.integration)
        self.assertEqual(res["updated"], 1)
        self.assertEqual(fake_otrs.queries, 1)

        rec.refresh_from_db()
        self.assertEqual(rec.operator_designation, "CLARO.RN.BLIVR001073")
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_SEND)
        self.assertIsNone(rec.email_sent_at)
        self.assertIsNone(rec.email_operation_key)
        self.assertEqual(rec.last_error_code, "")
        self.assertEqual(len(rec.designation_history), 1)
        self.assertEqual(rec.designation_history[0]["previous"], "ARIONF1073")
        self.assertEqual(rec.designation_history[0]["new"], "CLARO.RN.BLIVR001073")
        self.assertTrue(rec.events.filter(action="ORIGIN_DESIGNATION_UPDATED").exists())

    def test_cmdb_duplicate_cis_same_circuit_auto_releases_awaiting_confirmation(self):
        from aplicativos.integracoes.models import CMDBLinkMirror, CMDBOperatorMirror

        op = CMDBOperatorMirror.objects.create(source_config_item_id="5002", source_number="OP-5002", name="SPEED TELECOM")
        CMDBLinkMirror.objects.create(
            source_config_item_id="7423",
            source_number="36131002468",
            name="BANCO DO BRASIL - BD100000100843",
            business_project="Banco do Brasil",
            designation="BD100000100843",
            operator=op,
            city="MONTANHA",
            state="ES",
            circuit="2445530",
            deployment_state="Operacional",
            deployment_state_type="productive",
            is_present_in_source=True,
        )
        CMDBLinkMirror.objects.create(
            source_config_item_id="9860",
            source_number="36131002951",
            name="BANCO DO BRASIL - BD100000100843",
            business_project="Banco do Brasil",
            designation="BD100000100843",
            operator=op,
            city="MONTANHA",
            state="ES",
            circuit="2445530",
            deployment_state="Operacional",
            deployment_state_type="productive",
            is_present_in_source=True,
        )

        rec = ClaroPBrokerRecord.objects.create(
            rec_id="824260",
            recovery_number="824260",
            client_raw="BCO BRASIL",
            claro_designation="MOA/IP/00119",
            operator_designation="BD100000100843",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        raw_items = [{
            "num_recup": "824260",
            "designacao": "MOA/IP/00119",
            "designacao_operadora": "BD100000100843",
            "cliente": "BCO BRASIL",
            "operadora": "ARION",
            "item_rec": 1,
            "chamado_operadora": None,
            "data_abertura": "2026-12-23 12:45:00",
            "dh_registro_operadora": "2026-12-23 12:53:18",
        }]
        res = persist_collected_recs(raw_items, integration=self.integration)
        self.assertEqual(res["updated"], 1)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_SEND)
        self.assertTrue(rec.events.filter(action="AUTO_RELEASED_FOR_SEND").exists())

        # Genuine conflict across DIFFERENT projects in CMDB MUST still require human review!
        op2 = CMDBOperatorMirror.objects.create(source_config_item_id="5003", source_number="OP-5003", name="OUTRA ISP")
        CMDBLinkMirror.objects.create(
            source_config_item_id="9991",
            source_number="36131009991",
            name="CARREFOUR - BD100000999999",
            business_project="Carrefour",
            designation="BD100000999999",
            operator=op,
            city="SAO PAULO",
            state="SP",
            deployment_state="Operacional",
            deployment_state_type="productive",
            is_present_in_source=True,
        )
        CMDBLinkMirror.objects.create(
            source_config_item_id="9992",
            source_number="36131009992",
            name="CAIXA - BD100000999999",
            business_project="Caixa Econômica",
            designation="BD100000999999",
            operator=op2,
            city="CURITIBA",
            state="PR",
            deployment_state="Operacional",
            deployment_state_type="productive",
            is_present_in_source=True,
        )
        from .services.eligibility import evaluate_designation_eligibility
        elig_conflict = evaluate_designation_eligibility("BD100000999999", check_cmdb=True)
        self.assertTrue(elig_conflict.eligible)
        self.assertEqual(elig_conflict.cmdb_status, "ambiguous")
        self.assertTrue(elig_conflict.requires_human_review)

    def test_divergence_between_otrs_and_claro_routes_to_intervention_without_overwriting(self):
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="823875",
            recovery_number="823875",
            client_raw="PMSP/SMG/PROD",
            claro_designation="SPO/IP/87376",
            operator_designation="BL150000085863",
            project_code=ClaroPBrokerProject.DIVERSOS,
            canonical_project="Diversos",
            state=ClaroPBrokerState.REGISTERED,
            otrs_ticket_number="2026122336000266",
            operator_ticket_external="350259",
            claro_payload_meta={"otrs_correlation": {"status": "unequivocal", "mode": "post_send"}},
        )
        self.assertTrue(rec.has_ticket_divergence)
        self.assertEqual(rec.registration_origin_kind, "divergence")

        raw_items = [{
            "num_recup": "823875",
            "designacao": "SPO/IP/87376",
            "designacao_operadora": "BL150000085863",
            "cliente": "PMSP/SMG/PROD",
            "operadora": "ARION",
            "item_rec": 3,
            "chamado_operadora": "350259",
        }]
        res = persist_collected_recs(raw_items, integration=self.integration)
        self.assertEqual(res["updated"], 1)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.NEEDS_INTERVENTION)
        self.assertEqual(rec.last_error_code, "claro_ticket_conflict")
        self.assertEqual(rec.operator_ticket_external, "350259")
        self.assertEqual(rec.otrs_ticket_number, "2026122336000266")
        self.assertEqual(rec.registration_origin_kind, "divergence")
        self.assertTrue(rec.events.filter(action="EXTERNAL_TICKET_DIVERGENCE").exists())

        # Attempting registration MUST NOT overwrite 350259!
        portal = SimulatedClaroPortalClient(fixtures=[{
            "num_recup": "823875",
            "chamado_operadora": "350259",
        }])
        reg_res = register_ticket_on_claro(rec, portal_client=portal, integration=self.integration)
        self.assertFalse(reg_res["ok"])
        self.assertEqual(reg_res["status"], "conflict")
        self.assertEqual(len(portal.submitted_payloads), 0)

    def test_temporal_consistency_preserves_2min_skew_and_records_clock_delta(self):
        from datetime import datetime, timezone as dt_timezone

        sent_utc = datetime(2026, 12, 23, 15, 52, 21, tzinfo=dt_timezone.utc)
        now_utc = datetime(2026, 12, 23, 15, 59, 50, tzinfo=dt_timezone.utc)
        otrs_opened_utc = datetime(2026, 12, 23, 16, 0, 23, tzinfo=dt_timezone.utc)  # +33s ahead

        rec = ClaroPBrokerRecord.objects.create(
            rec_id="824266",
            recovery_number="824266",
            client_raw="BCO BRASIL",
            claro_designation="PKS/IP/00116",
            operator_designation="BD100000101933",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_OTRS_TICKET,
            email_sent_at=sent_utc,
            email_operation_key="PBK-824266-B9F4CF513308",
        )
        fake_otrs = FakeOTRSClient([{
            "ticket_id": 105921,
            "ticket_number": "2026122336000301",
            "title": "[BANCO DO BRASIL] - SOLICITAÇÃO DE TRATATIVA - REC: 824266 - BL: BD100000101933",
            "queue_name": "ATENDIMENTO",
            "state_name": "new",
            "create_time": otrs_opened_utc,
            "article_from": "arion@empresa.example",
            "article_body": "REC: 824266 BL: BD100000101933 PBK-824266-B9F4CF513308",
        }])
        loc = locate_otrs_ticket_for_record(
            rec,
            otrs_client=fake_otrs,
            window_minutes=30,
            simulation_mode=False,
            now=now_utc,
        )
        self.assertEqual(loc["status"], "located")
        rec.refresh_from_db()
        corr = rec.claro_payload_meta.get("otrs_correlation", {})
        self.assertEqual(corr.get("clock_delta_seconds"), 33.0)


class ClaroPBrokerRelease143Tests(TestCase):
    """Focused tests for Release 1.4.3:
    - Manual email resend with justification, permission, OTRS/Claro pre-check & REGISTER-failure guard;
    - Non-standard designations (ARIONF1073/ARIONN222) blocked automatically, manual exceptional override only;
    - Granular RBAC permissions enforced in backend views;
    - Default routing for all 5 projects including Diversos.
    """

    def setUp(self):
        bootstrap_access()
        self.admin = User.objects.create_superuser(
            username="pbroker_143_admin",
            email="admin143@arion.example",
            password="StrongPassword!123",
        )
        self.viewer = User.objects.create_user(
            username="pbroker_143_viewer",
            email="viewer143@arion.example",
            password="StrongPassword!123",
        )
        self.scope_group = Group.objects.create(name="PBroker 143 Test Scope All")
        GroupDataScope.objects.create(group=self.scope_group, mode=GroupDataScope.Mode.ALL)
        self.viewer.groups.add(self.scope_group)
        self.viewer.user_permissions.add(
            Permission.objects.get(codename="access_pbroker_panel"),
            Permission.objects.get(codename="view_pbroker_recs"),
        )
        self.operator = User.objects.create_user(
            username="pbroker_143_operator",
            email="op143@arion.example",
            password="StrongPassword!123",
        )
        self.operator.groups.add(self.scope_group)
        self.operator.user_permissions.add(
            Permission.objects.get(codename="access_pbroker_panel"),
            Permission.objects.get(codename="view_pbroker_recs"),
            Permission.objects.get(codename="send_pbroker_email"),
        )
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        cfg = dict(self.integration.config)
        cfg.update({
            "simulation_mode": True,
            "allow_real_external": False,
            "operation_mode": "automatic",
            "otrs_window_minutes": 30,
        })
        self.integration.config = cfg
        self.integration.save()
        ensure_default_aliases_and_email_configs()

    def test_default_email_configs_include_all_five_projects_with_default_recipients(self):
        configs = {c.project_code: c for c in ClaroPBrokerEmailConfig.objects.all()}
        self.assertEqual(len(configs), 5)
        self.assertIn(ClaroPBrokerProject.DIVERSOS, configs)
        for code, cfg in configs.items():
            self.assertEqual(cfg.recipients, "atendimento@grupoarion.com.br")
            self.assertEqual(cfg.cc, "nocatacado@grupoarion.com.br")
            self.assertTrue(cfg.active)
            self.assertTrue(cfg.auto_send_enabled)

    def test_resend_blocks_when_register_failed_or_ticket_already_exists_and_reconciles_existing_otrs(self):
        from .services.email_service import resend_solicitation_email

        # 1. Claro REGISTER failure MUST NEVER allow email resend
        rec_reg_fail = ClaroPBrokerRecord.objects.create(
            rec_id="829001",
            recovery_number="829001",
            client_raw="BCO BRASIL",
            claro_designation="PKS/IP/00901",
            operator_designation="BD100000109901",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.RECOVERABLE_FAILURE,
            failed_stage=ClaroPBrokerRecord.FailedStage.REGISTER,
            email_operation_key="PBK-829001-INITIAL01",
            email_sent_at=timezone.now() - timedelta(minutes=10),
        )
        res_reg = resend_solicitation_email(
            rec_reg_fail,
            actor=self.admin,
            justification="Tentativa indevida após erro de registro na Claro",
            integration=self.integration,
        )
        self.assertFalse(res_reg["ok"])
        self.assertEqual(res_reg["status"], "blocked_register_stage")

        # 2. If an OTRS ticket already exists when trying to resend, reconcile instead of duplicating
        rec_exists = ClaroPBrokerRecord.objects.create(
            rec_id="829002",
            recovery_number="829002",
            client_raw="ECT",
            claro_designation="SAI/IP/00902",
            operator_designation="BL300000829002",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            state=ClaroPBrokerState.NEEDS_INTERVENTION,
            failed_stage=ClaroPBrokerRecord.FailedStage.OTRS,
            email_operation_key="PBK-829002-INITIAL01",
            email_sent_at=timezone.now() - timedelta(minutes=40),
        )
        portal = SimulatedClaroPortalClient(fixtures=[{
            "num_recup": "829002",
            "designacao_operadora": "BL300000829002",
            "chamado_operadora": None,
        }])
        otrs_existing = FakeOTRSClient([{
            "ticket_id": 99002,
            "ticket_number": "2026122336099002",
            "title": "[CORREIOS (ECT)] - SOLICITAÇÃO DE TRATATIVA - REC: 829002 - BL: BL300000829002",
            "queue_name": "NOC - ATACADO",
            "state_name": "open",
            "create_time": timezone.now() - timedelta(minutes=5),
            "article_body": "REC: 829002 BL: BL300000829002",
        }])
        res_recon = resend_solicitation_email(
            rec_exists,
            actor=self.admin,
            justification="Ticket não apareceu no timeout anterior",
            integration=self.integration,
            portal_client=portal,
            otrs_client=otrs_existing,
        )
        self.assertFalse(res_recon["ok"])
        self.assertEqual(res_recon["status"], "already_exists_otrs")
        rec_exists.refresh_from_db()
        self.assertEqual(rec_exists.otrs_ticket_number, "2026122336099002")
        self.assertEqual(rec_exists.state, ClaroPBrokerState.AWAITING_CLARO_REGISTRATION)

    def test_resend_succeeds_with_unique_operation_key_and_preserves_history(self):
        from .services.email_service import resend_solicitation_email

        rec = ClaroPBrokerRecord.objects.create(
            rec_id="829003",
            recovery_number="829003",
            client_raw="ECT",
            claro_designation="SAI/IP/00903",
            operator_designation="BL300000829003",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            state=ClaroPBrokerState.NEEDS_INTERVENTION,
            failed_stage=ClaroPBrokerRecord.FailedStage.OTRS,
            email_operation_key="PBK-829003-FIRSTKEY",
            email_sent_at=timezone.now() - timedelta(minutes=45),
        )
        portal = SimulatedClaroPortalClient(fixtures=[{
            "num_recup": "829003",
            "designacao_operadora": "BL300000829003",
            "chamado_operadora": None,
        }])
        empty_otrs = FakeOTRSClient([])
        res = resend_solicitation_email(
            rec,
            actor=self.admin,
            justification="Confirmado que o e-mail inicial não chegou ao OTRS",
            integration=self.integration,
            portal_client=portal,
            otrs_client=empty_otrs,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "simulated")
        new_op_id = res["dispatch"].operation_id
        self.assertNotEqual(new_op_id, "PBK-829003-FIRSTKEY")
        self.assertTrue(new_op_id.startswith("PBK-829003-R"))
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_OTRS_TICKET)
        self.assertEqual(rec.email_operation_key, new_op_id)
        self.assertTrue(rec.events.filter(action="EMAIL_RESENT").exists())
        self.assertTrue(
            rec.email_dispatches.filter(operation_id=new_op_id).exists()
        )

    def test_non_standard_designation_blocked_automatically_but_allows_exceptional_manual_override(self):
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="829004",
            recovery_number="829004",
            client_raw="BCO BRASIL",
            claro_designation="SPO/IP/00904",
            operator_designation="ARIONF1073",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.BLOCKED_DESIGNATION,
        )
        # Regular automatic or manual dispatch MUST block ARIONF1073
        res_regular = dispatch_solicitation_email(rec, actor=self.admin, integration=self.integration)
        self.assertFalse(res_regular["ok"])
        self.assertEqual(res_regular["status"], "blocked_ineligible_designation")

        # Exceptional manual override requires justification >= 5 chars and authenticated actor
        res_no_just = dispatch_solicitation_email(
            rec,
            actor=self.admin,
            integration=self.integration,
            exceptional_designation_override=True,
            justification="ok",
        )
        self.assertFalse(res_no_just["ok"])
        self.assertEqual(res_no_just["status"], "blocked_ineligible_designation")

        # Valid exceptional manual override with justification succeeds and audits
        portal = SimulatedClaroPortalClient(fixtures=[{
            "num_recup": "829004",
            "designacao_operadora": "ARIONF1073",
            "chamado_operadora": None,
        }])
        res_ok = dispatch_solicitation_email(
            rec,
            actor=self.admin,
            integration=self.integration,
            portal_client=portal,
            otrs_client=FakeOTRSClient([]),
            exceptional_designation_override=True,
            justification="Autorizado pelo supervisor NOC para tratativa excepcional do circuito ARIONF1073",
        )
        self.assertTrue(res_ok["ok"])
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.AWAITING_OTRS_TICKET)
        last_ev = rec.events.order_by("-id").first()
        self.assertIsNotNone(last_ev)
        self.assertTrue(last_ev.metadata.get("exceptional_designation_override"))

    def test_granular_rbac_permissions_enforced_on_backend_endpoints(self):
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="829005",
            recovery_number="829005",
            client_raw="ECT",
            claro_designation="SAI/IP/00905",
            operator_designation="BL300000829005",
            project_code=ClaroPBrokerProject.CORREIOS,
            canonical_project="Correios",
            state=ClaroPBrokerState.AWAITING_CONFIRMATION,
        )
        # Viewer can see panel and detail, but cannot assign, collect, send, resend, link, register, reprocess or discard
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(reverse("claro_pbroker:index")).status_code, 200)
        self.assertEqual(self.client.get(reverse("claro_pbroker:detail", args=[rec.rec_id])).status_code, 200)
        self.assertEqual(self.client.post(reverse("claro_pbroker:assign-owner", args=[rec.rec_id])).status_code, 403)
        self.assertEqual(
            self.client.post(reverse("configuracoes:integracoes:claro-pbroker-enqueue"), {"job_type": "collect"}).status_code,
            403,
        )
        self.assertEqual(self.client.post(reverse("claro_pbroker:approve-send", args=[rec.rec_id])).status_code, 403)
        self.assertEqual(self.client.post(reverse("claro_pbroker:resend-email", args=[rec.rec_id])).status_code, 403)
        self.assertEqual(self.client.post(reverse("claro_pbroker:check-otrs", args=[rec.rec_id])).status_code, 403)
        self.assertEqual(self.client.post(reverse("claro_pbroker:set-ticket", args=[rec.rec_id])).status_code, 403)
        self.assertEqual(self.client.post(reverse("claro_pbroker:approve-register", args=[rec.rec_id])).status_code, 403)
        self.assertEqual(self.client.post(reverse("claro_pbroker:reprocess", args=[rec.rec_id])).status_code, 403)
        self.assertEqual(self.client.post(reverse("claro_pbroker:discard", args=[rec.rec_id])).status_code, 403)

        # Operator with send_pbroker_email still CANNOT resend (requires resend_pbroker_email)
        self.client.force_login(self.operator)
        self.assertEqual(
            self.client.post(
                reverse("claro_pbroker:resend-email", args=[rec.rec_id]),
                {"confirm_resend": "on", "justification": "Tentativa sem permissão específica"},
            ).status_code,
            403,
        )

        # Viewer without manage_pbroker_config cannot open config screen
        self.client.force_login(self.viewer)
        self.assertEqual(self.client.get(reverse("configuracoes:integracoes:claro-pbroker")).status_code, 403)


