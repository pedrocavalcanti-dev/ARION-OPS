"""Focused tests for ARION OPS 1.4.4 — Monitoramento de RECs Encerradas na Claro.

Covers all 14 operational, resilience, security, RBAC/Data Scope, UI/API, and
automation-protection scenarios with zero real external calls.
"""

from __future__ import annotations

from datetime import timedelta
import json

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from aplicativos.configuracoes.access_control import bootstrap_access
from aplicativos.configuracoes.models import GroupDataScope
from aplicativos.integracoes.models import (
    CMDBLinkMirror,
    CMDBOperatorMirror,
    IntegrationSyncState,
    OTRSTicket,
    OTRSTicketConfigItem,
)

from .clients.claro_portal import (
    ClaroPBrokerRateLimitError,
    ClaroPBrokerUnavailableError,
    ClaroPortalClient,
    HTTPResponseData,
    SimulatedClaroPortalClient,
)
from .models import (
    ClaroPBrokerClosedAlert,
    ClaroPBrokerClosedAlertRead,
    ClaroPBrokerClosedRecord,
    ClaroPBrokerJobRequest,
    ClaroPBrokerProject,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .services.closed_monitor import (
    CLOSED_SYNC_STATE_KEY,
    reconcile_closed_records_with_otrs,
    sync_closed_recs,
)
from .services.config_service import get_claro_pbroker_integration
from .services.email_service import dispatch_solicitation_email
from .services.registration_service import register_ticket_on_claro
from .services.worker_service import enqueue_job_request, worker_tick

User = get_user_model()


class ClaroClosedMonitorTests(TestCase):
    def setUp(self):
        bootstrap_access()
        self.admin = User.objects.create_superuser(
            username="closed_mon_admin",
            email="closedadmin@arion.example",
            password="StrongPassword!123",
        )
        self.integration = get_claro_pbroker_integration()
        self.integration.enabled = True
        cfg = dict(self.integration.config or {})
        cfg.update({
            "simulation_mode": True,
            "allow_real_external": False,
            "closed_monitor_enabled": True,
            "closed_monitor_interval_seconds": 120,
            "closed_monitor_pages_per_cycle": 3,
            "closed_monitor_active_probe_limit": 10,
        })
        self.integration.config = cfg
        self.integration.save()

        self.operator = CMDBOperatorMirror.objects.create(
            source_config_item_id="OP-CLARO",
            source_number="OP-CLARO",
            name="CLARO S.A.",
            is_present_in_source=True,
        )

    def _create_otrs_ticket(
        self,
        *,
        external_id: int,
        ticket_number: str,
        designation: str = "BD100000100843",
        client: str = "CLARO",
        project: str = "Banco do Brasil",
        business_status: str = "OPEN",
        is_present_in_queue: bool = True,
        created_hours_ago: int = 4,
    ) -> OTRSTicket:
        now = timezone.now()
        ticket = OTRSTicket.objects.create(
            external_id=external_id,
            ticket_number=ticket_number,
            title=f"Projeto {project} - CLARO S.A. - {designation}",
            queue_external_id=1,
            queue_name="NOC - ATACADO",
            external_state_id=1,
            external_state_name="open" if business_status == "OPEN" else "closed successful",
            business_status=business_status,
            is_business_open=business_status in {"OPEN", "PENDING", "SCHEDULED"},
            priority_name="3 normal",
            is_present_in_queue=is_present_in_queue,
            source_created_at=now - timedelta(hours=created_hours_ago),
            source_changed_at=now - timedelta(minutes=5),
        )
        link = CMDBLinkMirror.objects.create(
            source_config_item_id=f"CI-{external_id}",
            source_number=f"LN-{external_id}",
            name=f"{project} - {designation}",
            designation=designation,
            contracting_client=client,
            business_project=project,
            operator=self.operator,
            city="SAO PAULO",
            state="SP",
            deployment_state="Operacional",
            deployment_state_type="productive",
            is_present_in_source=True,
        )
        OTRSTicketConfigItem.objects.create(
            ticket=ticket,
            config_item_id=link.source_config_item_id,
            cmdb_link=link,
            is_present_in_source=True,
        )
        return ticket

    def _closed_fixture(
        self,
        *,
        rec_id: str,
        ticket_number: str = "",
        designation: str = "BD100000100843",
        cliente: str = "BCO BRASIL",
        status: str = "F",
        reaberto=None,
        opened_at: str = "2026-12-23 12:45:00",
        closed_at: str = "2026-12-23 13:13:00",
        fato: str = "QUEDA DE LINK",
        causa: str = "SEM FALHAS",
        acao: str = "VALIDADO COM CLIENTE",
    ) -> dict:
        return {
            "num_recup": rec_id,
            "chamado_operadora": ticket_number,
            "cliente": cliente,
            "operadora": "ARION",
            "designacao": "MOA/IP/00119",
            "designacao_operadora": designation,
            "acesso_lp_claro": "LP-100843",
            "data_abertura": opened_at,
            "dh_fechamento": closed_at,
            "status": status,
            "ticket_reaberto": reaberto,
            "fato": fato,
            "causa": causa,
            "acao": acao,
            "senha": "SENHA-SECRETA-NAO-PERSISTIR",
        }

    def test_closed_rec_open_otrs_creates_deduplicated_alert_strips_password_and_resolves_when_otrs_closes(self):
        ticket = self._create_otrs_ticket(
            external_id=105923,
            ticket_number="2026122336000328",
            designation="BD100000100843",
            business_status="OPEN",
            created_hours_ago=6,
        )
        # Another active ticket NOT closed in Claro (verifies tab count is a subset of Todos, never added again)
        self._create_otrs_ticket(
            external_id=105999,
            ticket_number="2026122336000999",
            designation="BL999999999999",
            business_status="PENDING",
            created_hours_ago=2,
        )
        now_br = timezone.localtime(timezone.now())
        closed_str = (now_br - timedelta(minutes=15)).strftime("%Y-%m-%d %H:%M:00")
        opened_str = (now_br - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:00")

        portal = SimulatedClaroPortalClient(
            closed_fixtures=[
                self._closed_fixture(
                    rec_id="824260",
                    ticket_number="2026122336000328",
                    designation="BD100000100843",
                    opened_at=opened_str,
                    closed_at=closed_str,
                )
            ]
        )

        # Cycle 1: detects closure + creates 1 alert
        res1 = sync_closed_recs(portal_client=portal, force=True)
        self.assertEqual(res1["open_in_otrs"], 1)
        self.assertEqual(res1["alerts_created"], 1)
        rec = ClaroPBrokerClosedRecord.objects.get(rec_id="824260")
        self.assertEqual(rec.correlation_status, ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS)
        self.assertEqual(rec.otrs_ticket_external_id, 105923)
        # Ensure closing password was NEVER stored anywhere
        self.assertNotIn("SENHA-SECRETA", json.dumps(rec.history))
        self.assertEqual(ClaroPBrokerClosedAlert.objects.filter(status=ClaroPBrokerClosedAlert.Status.ACTIVE).count(), 1)

        # Cycle 2: running again MUST NOT duplicate alerts!
        res2 = sync_closed_recs(portal_client=portal, force=True)
        self.assertEqual(res2["alerts_created"], 0)
        self.assertEqual(ClaroPBrokerClosedAlert.objects.count(), 1)

        # UI /chamados/ checks: Todos=2 (not 3!), Encerrados na Claro=1
        self.client.force_login(self.admin)
        resp_all = self.client.get(reverse("chamados:index"))
        self.assertEqual(resp_all.status_code, 200)
        self.assertEqual(resp_all.context["tab_counts"]["all"], 2)
        self.assertEqual(resp_all.context["tab_counts"]["claro_closed"], 1)
        self.assertContains(resp_all, "Encerrado na Claro")
        self.assertContains(resp_all, "Chamado encerrado na Claro")

        # Mark alert as read -> alert leaves unread banner, ticket STAYS in Encerrados na Claro tab!
        alert = ClaroPBrokerClosedAlert.objects.first()
        resp_read = self.client.post(reverse("chamados:claro_alert_read", args=[alert.pk]))
        self.assertEqual(resp_read.status_code, 200)
        self.assertTrue(ClaroPBrokerClosedAlertRead.objects.filter(alert=alert, user=self.admin).exists())

        resp_tab = self.client.get(reverse("chamados:index") + "?tab=claro_closed")
        self.assertEqual(resp_tab.status_code, 200)
        self.assertEqual(resp_tab.context["tab_counts"]["claro_closed"], 1)
        self.assertEqual(len(resp_tab.context["claro_closed_alerts"]), 0)
        self.assertContains(resp_tab, "824260")
        self.assertContains(resp_tab, "https://nocclaro.com.br/pbroker/#/recs-encerradas")

        # Detail JSON returns claro_closure block without password
        resp_detail = self.client.get(reverse("chamados:detail", args=[ticket.external_id]))
        self.assertEqual(resp_detail.status_code, 200)
        payload = resp_detail.json()
        self.assertIsNotNone(payload["claro_closure"])
        self.assertEqual(payload["claro_closure"]["rec_id"], "824260")
        self.assertEqual(payload["claro_closure"]["causa"], "SEM FALHAS")
        self.assertNotIn("senha", json.dumps(payload["claro_closure"]).lower())

        # Analyst closes ticket in OTRS -> next local reconcile resolves alert & removes from tab WITHOUT deleting mirror!
        ticket.business_status = "RESOLVED"
        ticket.external_state_name = "resolvido"
        ticket.save(update_fields=("business_status", "external_state_name"))
        rec_stats = reconcile_closed_records_with_otrs()
        self.assertEqual(rec_stats["resolved"], 1)
        rec.refresh_from_db()
        self.assertEqual(rec.correlation_status, ClaroPBrokerClosedRecord.CorrelationStatus.CLOSED_IN_OTRS)
        self.assertIsNotNone(rec.resolved_at)
        alert.refresh_from_db()
        self.assertEqual(alert.status, ClaroPBrokerClosedAlert.Status.RESOLVED_OTRS_CLOSED)
        resp_after = self.client.get(reverse("chamados:index") + "?tab=claro_closed")
        self.assertEqual(resp_after.context["tab_counts"]["claro_closed"], 0)
        self.assertTrue(ClaroPBrokerClosedRecord.objects.filter(rec_id="824260").exists())

    def test_no_otrs_ticket_and_designation_divergence_route_safely_without_false_alert(self):
        self._create_otrs_ticket(
            external_id=200101,
            ticket_number="2026122336000501",
            designation="BL111111111111",
            business_status="OPEN",
            created_hours_ago=5,
        )
        now_br = timezone.localtime(timezone.now())
        closed_str = (now_br - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:00")
        portal = SimulatedClaroPortalClient(
            closed_fixtures=[
                self._closed_fixture(rec_id="830001", ticket_number="", designation="BL222222222222", closed_at=closed_str),
                # Ticket matches exact number, but designation completely diverges from CMDB link & title!
                self._closed_fixture(rec_id="830002", ticket_number="2026122336000501", designation="BL999999999999", closed_at=closed_str),
            ]
        )
        res = sync_closed_recs(portal_client=portal, force=True)
        self.assertEqual(res["open_in_otrs"], 0)
        self.assertEqual(res["needs_review"], 1)
        self.assertEqual(res["alerts_created"], 0)
        self.assertEqual(
            ClaroPBrokerClosedRecord.objects.get(rec_id="830001").correlation_status,
            ClaroPBrokerClosedRecord.CorrelationStatus.NO_OTRS_TICKET,
        )
        div = ClaroPBrokerClosedRecord.objects.get(rec_id="830002")
        self.assertEqual(div.correlation_status, ClaroPBrokerClosedRecord.CorrelationStatus.NEEDS_REVIEW)
        self.assertIn("Divergência de designação", div.correlation_note)

    def test_manual_ticket_old_rec_closed_recently_and_pagination_captured_correctly(self):
        # Ticket opened manually by analyst (NO ClaroPBrokerRecord exists for it!)
        self._create_otrs_ticket(
            external_id=200201,
            ticket_number="2026122336000777",
            designation="BL600000100346",
            project="Caixa Econômica",
            business_status="SCHEDULED",
            created_hours_ago=240,  # Opened 10 days ago!
        )
        now_br = timezone.localtime(timezone.now())
        # Old REC opened 10 days ago, closed 5 minutes ago -> sorted first by dh_fechamento!
        fixtures = [
            self._closed_fixture(
                rec_id="823984",
                ticket_number="2026122336000777",
                designation="BL600000100346",
                cliente="CEF",
                opened_at=(now_br - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:00"),
                closed_at=(now_br - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:00"),
            )
        ]
        # Add 115 older closed RECs so pagination crosses page 1 -> page 2
        for i in range(115):
            fixtures.append(
                self._closed_fixture(
                    rec_id=f"700{i:03d}",
                    ticket_number="",
                    designation=f"BL000000700{i:03d}",
                    opened_at=(now_br - timedelta(days=20)).strftime("%Y-%m-%d %H:%M:00"),
                    closed_at=(now_br - timedelta(hours=5 + i)).strftime("%Y-%m-%d %H:%M:00"),
                )
            )
        portal = SimulatedClaroPortalClient(closed_fixtures=fixtures)
        res = sync_closed_recs(portal_client=portal, force=True, pages_override=2)
        self.assertEqual(res["pages_fetched"], 2)
        self.assertEqual(res["rows_processed"], 116)
        self.assertEqual(res["open_in_otrs"], 1)
        rec = ClaroPBrokerClosedRecord.objects.get(rec_id="823984")
        self.assertEqual(rec.otrs_ticket_number, "2026122336000777")
        self.assertEqual(rec.correlation_status, ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS)

    def test_reopening_confirmed_by_origin_updates_alert_and_new_closure_generates_new_alert(self):
        self._create_otrs_ticket(
            external_id=200301,
            ticket_number="2026122336000801",
            designation="BD100000801000",
            business_status="OPEN",
            created_hours_ago=8,
        )
        now_br = timezone.localtime(timezone.now())
        closed_1 = (now_br - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:00")
        closed_2 = (now_br - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:00")

        # 1. Initial closure
        portal_1 = SimulatedClaroPortalClient(
            closed_fixtures=[
                self._closed_fixture(rec_id="840001", ticket_number="2026122336000801", designation="BD100000801000", closed_at=closed_1)
            ],
            detail_overrides={"840001": {"num_recup": "840001", "status": "F", "ticket_reaberto": None}},
        )
        res1 = sync_closed_recs(portal_client=portal_1, force=True)
        self.assertEqual(res1["alerts_created"], 1)

        # 2. Missing from a page or API error MUST NOT mark as reopened!
        portal_missing = SimulatedClaroPortalClient(closed_fixtures=[], detail_overrides={})
        sync_closed_recs(portal_client=portal_missing, force=True)
        self.assertEqual(
            ClaroPBrokerClosedRecord.objects.get(rec_id="840001").correlation_status,
            ClaroPBrokerClosedRecord.CorrelationStatus.OPEN_IN_OTRS,
        )

        # 3. Confirmed reopening via origin detail (status='A', ticket_reaberto=1)
        portal_reopen = SimulatedClaroPortalClient(
            closed_fixtures=[],
            detail_overrides={"840001": {"num_recup": "840001", "status": "A", "ticket_reaberto": 1}},
        )
        res_reopen = sync_closed_recs(portal_client=portal_reopen, force=True)
        self.assertEqual(res_reopen["reopened_confirmed"], 1)
        rec = ClaroPBrokerClosedRecord.objects.get(rec_id="840001")
        self.assertEqual(rec.correlation_status, ClaroPBrokerClosedRecord.CorrelationStatus.REOPENED_IN_CLARO)
        self.assertEqual(
            ClaroPBrokerClosedAlert.objects.get(closed_record=rec, closure_cycle=1).status,
            ClaroPBrokerClosedAlert.Status.RESOLVED_CLARO_REOPENED,
        )

        # 4. Subsequent new closure after reopening -> increments closure_cycle and generates a NEW alert!
        portal_reclosed = SimulatedClaroPortalClient(
            closed_fixtures=[
                self._closed_fixture(rec_id="840001", ticket_number="2026122336000801", designation="BD100000801000", closed_at=closed_2)
            ],
            detail_overrides={"840001": {"num_recup": "840001", "status": "F", "ticket_reaberto": None}},
        )
        res_reclosed = sync_closed_recs(portal_client=portal_reclosed, force=True)
        self.assertEqual(res_reclosed["alerts_created"], 1)
        rec.refresh_from_db()
        self.assertEqual(rec.closure_cycle, 2)
        self.assertEqual(ClaroPBrokerClosedAlert.objects.filter(closed_record=rec).count(), 2)
        self.assertEqual(
            ClaroPBrokerClosedAlert.objects.get(closed_record=rec, closure_cycle=2).status,
            ClaroPBrokerClosedAlert.Status.ACTIVE,
        )

    def test_rate_limit_reserve_http_429_and_api_failure_preserve_previous_snapshot(self):
        self._create_otrs_ticket(
            external_id=200401,
            ticket_number="2026122336000901",
            designation="BD100000901000",
            business_status="OPEN",
            created_hours_ago=4,
        )
        now_br = timezone.localtime(timezone.now())
        closed_str = (now_br - timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:00")
        portal_ok = SimulatedClaroPortalClient(
            closed_fixtures=[
                self._closed_fixture(rec_id="850001", ticket_number="2026122336000901", designation="BD100000901000", closed_at=closed_str)
            ]
        )
        sync_closed_recs(portal_client=portal_ok, force=True)
        self.assertEqual(ClaroPBrokerClosedRecord.objects.count(), 1)

        # Low rate limit stops before consuming main automation reserve
        portal_low_rl = SimulatedClaroPortalClient(closed_fixtures=[], rate_limit_remaining=10)
        res_rl = sync_closed_recs(portal_client=portal_low_rl, force=True)
        self.assertTrue(res_rl["rate_limited"])
        self.assertEqual(res_rl["pages_fetched"], 0)
        self.assertEqual(ClaroPBrokerClosedRecord.objects.count(), 1)

        # HTTP 429 on real client raises ClaroPBrokerRateLimitError with Retry-After and preserves snapshot
        def fake_http(**kwargs):
            return HTTPResponseData(
                status_code=429,
                body_text='{"message":"Too Many Attempts"}',
                headers={"X-RateLimit-Limit": "200", "X-RateLimit-Remaining": "0", "Retry-After": "45"},
            )

        real_like = ClaroPortalClient(
            username="u",
            password="p",
            max_retries=0,
            http_requester=fake_http,
            login_transport=lambda *a: "tok",
            sleep_fn=lambda _s: None,
        )
        with self.assertRaises(ClaroPBrokerRateLimitError) as ctx:
            real_like.list_closed_recs(page=1, per_page=20)
        self.assertEqual(ctx.exception.retry_after_seconds, 45)
        self.assertEqual(real_like.rate_limit_snapshot()["remaining"], 0)

        # API 503 preserves previous mirror snapshot and increments failure_count
        portal_err = SimulatedClaroPortalClient(closed_fault=ClaroPBrokerUnavailableError(error_code="http_503"))
        res_err = sync_closed_recs(portal_client=portal_err, force=True)
        self.assertTrue(res_err["failed"])
        self.assertEqual(ClaroPBrokerClosedRecord.objects.count(), 1)
        st = IntegrationSyncState.objects.get(key=CLOSED_SYNC_STATE_KEY)
        self.assertEqual(st.failure_count, 1)
        self.assertTrue(bool(st.last_error))

    def test_automation_protection_blocks_email_and_registration_for_closed_rec(self):
        now_br = timezone.localtime(timezone.now())
        closed_str = (now_br - timedelta(minutes=8)).strftime("%Y-%m-%d %H:%M:00")
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="860001",
            recovery_number="860001",
            client_raw="BCO BRASIL",
            claro_designation="MOA/IP/00860",
            operator_designation="BD100000860001",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_SEND,
        )
        portal = SimulatedClaroPortalClient(
            closed_fixtures=[
                self._closed_fixture(
                    rec_id="860001",
                    ticket_number="",
                    designation="BD100000860001",
                    closed_at=closed_str,
                )
            ]
        )
        # Sync reconciles the active ClaroPBrokerRecord and transitions it safely out of AWAITING_SEND
        res = sync_closed_recs(portal_client=portal, force=True)
        self.assertEqual(res["active_pbroker_reconciled"], 1)
        rec.refresh_from_db()
        self.assertEqual(rec.state, ClaroPBrokerState.DISCARDED)
        self.assertTrue(rec.events.filter(action="ORIGIN_CLOSED_RECONCILED").exists())

        # Even if another record is still in AWAITING_SEND or AWAITING_CLARO_REGISTRATION, direct guard blocks it!
        rec2 = ClaroPBrokerRecord.objects.create(
            rec_id="860002",
            recovery_number="860002",
            client_raw="BCO BRASIL",
            claro_designation="MOA/IP/00862",
            operator_designation="BD100000860002",
            project_code=ClaroPBrokerProject.BB,
            canonical_project="Banco do Brasil",
            state=ClaroPBrokerState.AWAITING_SEND,
            otrs_ticket_number="2026122336000950",
        )
        ClaroPBrokerClosedRecord.objects.create(
            rec_id="860002",
            operator_ticket_number="2026122336000950",
            portal_status="F",
            ticket_reaberto=False,
        )
        email_res = dispatch_solicitation_email(rec2, actor=self.admin, integration=self.integration)
        self.assertFalse(email_res["ok"])
        self.assertEqual(email_res["status"], "blocked_origin_closed")

        rec2.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
        rec2.save(update_fields=("state",))
        reg_res = register_ticket_on_claro(rec2, actor=self.admin, integration=self.integration, portal_client=portal)
        self.assertFalse(reg_res["ok"])
        self.assertEqual(reg_res["status"], "blocked_origin_closed")

    def test_rbac_permission_and_worker_job_enqueue_for_closed_monitor(self):
        ticket = self._create_otrs_ticket(
            external_id=200501,
            ticket_number="2026122336000991",
            designation="BD100000991000",
            business_status="OPEN",
        )
        closed_rec = ClaroPBrokerClosedRecord.objects.create(
            rec_id="870001",
            operator_ticket_number="2026122336000991",
            operator_designation="BD100000991000",
            portal_status="F",
            ticket_reaberto=False,
            portal_closed_at=timezone.now() - timedelta(minutes=10),
        )
        reconcile_closed_records_with_otrs()
        alert = ClaroPBrokerClosedAlert.objects.get(closed_record=closed_rec)

        # User with view_operational_tickets ONLY (without view_pbroker_closed_monitor)
        limited_group = Group.objects.create(name="Somente Chamados Sem Monitor Claro")
        GroupDataScope.objects.create(group=limited_group, mode=GroupDataScope.Mode.ALL)
        limited_user = User.objects.create_user(
            username="limited_tickets_user",
            email="limited@arion.example",
            password="StrongPassword!123",
        )
        limited_user.groups.add(limited_group)
        limited_user.user_permissions.add(Permission.objects.get(codename="view_operational_tickets"))

        self.client.force_login(limited_user)
        resp = self.client.get(reverse("chamados:index"))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context["can_view_claro_closed"])
        self.assertNotContains(resp, "Encerrados na Claro")
        resp_det = self.client.get(reverse("chamados:detail", args=[ticket.external_id]))
        self.assertIsNone(resp_det.json()["claro_closure"])
        resp_read = self.client.post(reverse("chamados:claro_alert_read", args=[alert.pk]))
        self.assertEqual(resp_read.status_code, 403)

        # Enqueue SYNC_CLOSED job works via worker_tick even when automation writes are paused
        cfg = dict(self.integration.config)
        cfg["paused"] = True
        self.integration.config = cfg
        self.integration.save()
        job = enqueue_job_request(ClaroPBrokerJobRequest.JobType.SYNC_CLOSED, requested_by=self.admin)
        portal = SimulatedClaroPortalClient(closed_fixtures=[])
        outcome = worker_tick(portal_client=portal)
        self.assertIsNotNone(outcome)
        job.refresh_from_db()
        self.assertEqual(job.status, ClaroPBrokerJobRequest.Status.COMPLETED)
