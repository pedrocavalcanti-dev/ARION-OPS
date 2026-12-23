"""Focused tests for unified ServiceUp / OTRS GenericInterface integration."""
from datetime import datetime, timedelta, timezone as dt_timezone
from io import BytesIO
import json
import urllib.error
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from aplicativos.claro_pbroker.models import ClaroPBrokerRecord, ClaroPBrokerState
from aplicativos.claro_pbroker.services.otrs_locator import locate_otrs_ticket_for_record
from aplicativos.integracoes.clients.factory import (
    configured_cmdb_client,
    configured_otrs_client,
    otrs_configuration_notice,
    serviceup_configuration_notice,
)
from aplicativos.integracoes.clients.serviceup import ServiceUpClient
from aplicativos.integracoes.models import (
    CMDBLinkMirror,
    Integration,
    IntegrationSyncState,
    OTRSBacklogHistory,
    OTRSBacklogInterval,
    OTRSStateMapping,
    OTRSTicket,
    OTRSTicketConfigItem,
    OTRSTicketEvent,
)
from aplicativos.integracoes.otrs_queues import COCKPIT_QUEUE_NAMES, NOC_HISTORY_SCOPE, TRIAGE_QUEUE_NAME
from aplicativos.integracoes.services.errors import (
    IntegrationNotConfigured,
    OTRSAuthenticationError,
    OTRSRateLimitError,
)
from aplicativos.integracoes.services.otrs_backlog_history import sync_history
from aplicativos.integracoes.services.otrs_sync import OTRSSyncService
from aplicativos.relatorios.services.penalty_ticket_lookup import lookup_general_otrs


class _FakeHTTPResponse:
    def __init__(self, payload: dict):
        self._raw = json.dumps(payload).encode("utf-8")

    def read(self, _limit=-1):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeServiceUpOpener:
    """In-memory GenericInterface responder for CMDB + GenericTicketConnectorREST."""

    def __init__(self, *, tickets=None, histories=None, fail_first_429=False, expire_session_once=False):
        self.tickets = {int(t["TicketID"]): t for t in (tickets or ())}
        self.histories = {int(k): v for k, v in (histories or {}).items()}
        self.calls = []
        self.fail_first_429 = fail_first_429
        self.expire_session_once = expire_session_once
        self._429_done = False
        self._expired_done = False
        self._session_counter = 0

    def open(self, request, timeout=15):
        url = request.full_url
        method = request.get_method()
        body = json.loads(request.data.decode("utf-8")) if request.data else {}
        self.calls.append((method, url, body))

        if self.fail_first_429 and not self._429_done and "TicketSearch" in url:
            self._429_done = True
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {"Retry-After": "0.01"}, BytesIO(b""))

        if "GenericTicketConnectorREST/Session" in url:
            self._session_counter += 1
            return _FakeHTTPResponse({"SessionID": f"SESS-{self._session_counter}"})

        if self.expire_session_once and not self._expired_done and "TicketSearch" in url:
            self._expired_done = True
            return _FakeHTTPResponse({"Error": {"ErrorCode": "TicketSearch.AuthFail", "ErrorMessage": "SessionID is invalid!"}})

        if "CMDB/ConfigItemSearch" in url:
            return _FakeHTTPResponse({"ConfigItemIDs": [6147]})

        if "CMDB/ConfigItemGet" in url:
            return _FakeHTTPResponse({"ConfigItem": [{"ConfigItemID": "6147", "Name": "LINK TESTE", "Class": "Links de internet"}]})

        if "GenericTicketConnectorREST/TicketSearch" in url:
            ids = []
            queues = set(body.get("Queues") or ())
            tn = body.get("TicketNumber")
            title_pat = (body.get("Title") or "").strip("*").casefold()
            body_pat = (body.get("MIMEBase_Body") or "").strip("*").casefold()
            for tid, tk in sorted(self.tickets.items(), reverse=True):
                if queues and tk.get("Queue") not in queues:
                    continue
                if tn:
                    if tn.endswith("*"):
                        if not str(tk.get("TicketNumber", "")).startswith(tn[:-1]):
                            continue
                    elif str(tk.get("TicketNumber", "")) != tn:
                        continue
                if title_pat and title_pat not in str(tk.get("Title", "")).casefold():
                    continue
                if body_pat:
                    articles = tk.get("Article") or []
                    if not any(body_pat in str(a.get("Body", "")).casefold() for a in articles):
                        continue
                ids.append(str(tid))
            limit = int(body.get("Limit") or 500)
            return _FakeHTTPResponse({"TicketID": ids[:limit]} if ids else {})

        if "GenericTicketConnectorREST/TicketHistory/" in url:
            id_part = url.split("GenericTicketConnectorREST/TicketHistory/", 1)[1].split("?", 1)[0]
            req_ids = [int(x) for x in id_part.split(",") if x.isdigit()]
            return _FakeHTTPResponse({
                "TicketHistory": [
                    {"TicketID": str(tid), "History": self.histories.get(tid, [])}
                    for tid in req_ids
                    if tid in self.histories or tid in self.tickets
                ]
            })

        if "GenericTicketConnectorREST/Ticket/" in url:
            id_part = url.split("GenericTicketConnectorREST/Ticket/", 1)[1].split("?", 1)[0]
            req_ids = [int(x) for x in id_part.split(",") if x.isdigit()]
            return _FakeHTTPResponse({
                "Ticket": [self.tickets[tid] for tid in req_ids if tid in self.tickets]
            })

        raise urllib.error.HTTPError(url, 404, "Not Found", {}, BytesIO(b""))


def _sample_ticket(
    tid,
    *,
    tn=None,
    title="RESTAURAÇÃO - LINK TESTE",
    queue="NOC - ATACADO",
    queue_id=107,
    state="em atendimento",
    state_id=10,
    state_type="open",
    created="2026-12-21 17:20:12",
    changed="2026-12-23 09:17:03",
    closed="",
    closing_code="",
    resolved_at="",
    responsibility="Procedente",
    ativo_rede2=None,
    ativo_rede=None,
    articles=None,
):
    dfs = []
    if closing_code:
        dfs.append({"Name": "CodigoFechamento", "Value": closing_code})
    if resolved_at:
        dfs.append({"Name": "ticketResolvido", "Value": resolved_at})
    if responsibility:
        dfs.append({"Name": "RvalidacaoProcedenteImprocedente", "Value": responsibility})
    if ativo_rede2 is not None:
        dfs.append({"Name": "AtivodeRede2", "Value": ativo_rede2})
    if ativo_rede is not None:
        dfs.append({"Name": "AtivoRede", "Value": ativo_rede})
    return {
        "TicketID": tid,
        "TicketNumber": tn or f"20261221360{tid}",
        "Title": title,
        "QueueID": queue_id,
        "Queue": queue,
        "StateID": state_id,
        "State": state,
        "StateType": state_type,
        "PriorityID": 3,
        "Priority": "Medio",
        "TypeID": 2,
        "Type": "Restauração",
        "ServiceID": 584,
        "Service": "Rede / Conectividade::Indisponibilidade",
        "SLAID": 44,
        "SLA": "24 Horas",
        "ResponsibleID": 153,
        "Responsible": "analista@grupoarion.com.br",
        "CustomerID": "CSTI ARION",
        "UnlockTimeout": 1797941848,
        "UntilTime": 0,
        "EscalationTime": 0,
        "EscalationUpdateTime": 0,
        "EscalationResponseTime": 0,
        "EscalationSolutionTime": 0,
        "Created": created,
        "Changed": changed,
        "Closed": closed,
        "DynamicField": dfs,
        "Article": articles or [],
    }


class ServiceUpClientTests(TestCase):
    def test_requires_https_and_credentials(self):
        with self.assertRaises(IntegrationNotConfigured):
            ServiceUpClient(base_url="http://suporte.example/Webservice", username="u", password="p")
        with self.assertRaises(IntegrationNotConfigured):
            ServiceUpClient(base_url="https://suporte.example/Webservice", username="", password="p")

    def test_session_reuse_retry_429_and_session_renewal(self):
        t1 = _sample_ticket(1001, ativo_rede2=["6147"])
        opener = _FakeServiceUpOpener(
            tickets=[t1],
            histories={1001: [{"HistoryType": "NewTicket", "CreateTime": "2026-12-21 17:20:12", "QueueID": 107, "StateID": 10, "Name": "%%2026%%NOC - ATACADO%%Medio%%em atendimento%%1001"}]},
            fail_first_429=True,
        )
        sleeps = []
        client = ServiceUpClient(
            base_url="https://suporte.example/otrs/nph-genericinterface.pl/Webservice",
            username="ops", password="secret-value", opener=opener, sleep_func=sleeps.append,
        )
        result = client.test_otrs_connection()
        self.assertTrue(result["ok"])
        self.assertEqual(result["sample_ticket_id"], 1001)
        self.assertEqual(client.metrics["rate_limited"], 1)
        self.assertEqual(client.metrics["retries"], 1)
        self.assertEqual(client.metrics["session_requests"], 1)
        # Ensure password NEVER appears in GET URLs!
        for method, url, _body in opener.calls:
            if method == "GET":
                self.assertNotIn("secret-value", url)
                self.assertIn("SessionID=SESS-1", url)

    def test_session_expiration_triggers_single_reauth(self):
        t1 = _sample_ticket(1002)
        opener = _FakeServiceUpOpener(tickets=[t1], expire_session_once=True)
        client = ServiceUpClient(
            base_url="https://suporte.example/otrs/nph-genericinterface.pl/Webservice",
            username="ops", password="secret", opener=opener,
        )
        ids = client.ticket_search({"Queues": ["NOC - ATACADO"], "Limit": 5})
        self.assertEqual(ids, [1002])
        self.assertEqual(client.metrics["session_requests"], 2)


class ServiceUpFactoryTests(TestCase):
    @patch("aplicativos.integracoes.clients.factory.get_secret_protector")
    def test_single_credential_powers_both_cmdb_and_otrs(self, protector_mock):
        protector_mock.return_value.unprotect.return_value = "dec-secret"
        cmdb = Integration.objects.create(
            key=Integration.Key.CMDB,
            name="ServiceUp — CMDB e OTRS",
            enabled=True,
            username="api@grupoarion.com.br",
            secret_ciphertext="ENC",
            config={"base_url": "https://suporte.example/otrs/nph-genericinterface.pl/Webservice", "timeout": 20, "verify_tls": True, "batch_size": 50},
        )
        otrs = Integration.objects.create(key=Integration.Key.OTRS, name="ServiceUp — OTRS", enabled=True)

        self.assertEqual(serviceup_configuration_notice(cmdb), "")
        self.assertEqual(otrs_configuration_notice(otrs), "")

        c1 = configured_cmdb_client(cmdb)
        c2 = configured_otrs_client(otrs)
        self.assertIsInstance(c1, ServiceUpClient)
        self.assertIsInstance(c2, ServiceUpClient)
        self.assertEqual(c1.base_url, c2.base_url)
        self.assertEqual(c1.username, c2.username)

        # Disabling OTRS disables OTRS notice without exposing secrets
        otrs.enabled = False
        otrs.save(update_fields=("enabled",))
        self.assertTrue(bool(otrs_configuration_notice(otrs)))


class OTRSApiSyncParityTests(TestCase):
    def setUp(self):
        self.link1 = CMDBLinkMirror.objects.create(source_config_item_id="6147", name="LINK 1")
        self.link2 = CMDBLinkMirror.objects.create(source_config_item_id="6005", name="LINK 2")

    def test_full_sync_preserves_mysql_events_and_extracts_current_plus_history_cis(self):
        # Ticket 105823 has current AtivodeRede2=6147; Ticket 98573 had AtivodeRede2 changed from 6005->6147 (multi-CI);
        # Ticket 69927 uses legacy AtivoRede=6005.
        t1 = _sample_ticket(
            105823, tn="2026122136000761", state="closed successful", state_id=2, state_type="closed",
            closing_code="SemIntervencaoTecnica", resolved_at="2026-12-22 09:17:28",
            closed="2026-12-23 09:17:03", ativo_rede2=["6147"],
        )
        t2 = _sample_ticket(
            98573, tn="2026091136000111", queue="NOC - RETIRA EQUIPAMENTO", queue_id=165,
            state="em atendimento", state_id=10, ativo_rede2=[],  # cleared in UI after linking!
        )
        t3 = _sample_ticket(
            69927, tn="2025021936000010", queue="NOC - TRIAGEM", queue_id=181,
            state="Pendente", state_id=11, state_type="pending reminder", ativo_rede=["6005"],
        )
        histories = {
            105823: [
                {"HistoryType": "NewTicket", "CreateTime": "2026-12-21 17:20:12", "QueueID": 107, "StateID": 10, "Name": "%%2026122136000761%%NOC - ATACADO%%Medio%%em atendimento%%105823"},
                {"HistoryType": "TicketDynamicFieldUpdate", "CreateTime": "2026-12-21 17:26:06", "QueueID": 107, "StateID": 10, "Name": "%%FieldName%%AtivodeRede2%%Value%%6147%%OldValue%%"},
                {"HistoryType": "StateUpdate", "CreateTime": "2026-12-23 09:17:03", "QueueID": 107, "StateID": 2, "Name": "%%em atendimento%%closed successful%%"},
            ],
            98573: [
                {"HistoryType": "NewTicket", "CreateTime": "2026-09-11 11:23:00", "QueueID": 165, "StateID": 10, "Name": "%%2026091136000111%%NOC - RETIRA EQUIPAMENTO%%Medio%%em atendimento%%98573"},
                {"HistoryType": "TicketDynamicFieldUpdate", "CreateTime": "2026-09-11 11:23:00", "QueueID": 165, "StateID": 10, "Name": "%%FieldName%%AtivodeRede2%%Value%%6005%%OldValue%%"},
                {"HistoryType": "TicketDynamicFieldUpdate", "CreateTime": "2026-09-11 11:39:37", "QueueID": 165, "StateID": 10, "Name": "%%FieldName%%AtivodeRede2%%Value%%6147%%OldValue%%6005"},
                {"HistoryType": "TicketDynamicFieldUpdate", "CreateTime": "2026-09-11 11:45:00", "QueueID": 165, "StateID": 10, "Name": "%%FieldName%%AtivodeRede2%%Value%%%%OldValue%%6147"},
            ],
            69927: [
                {"HistoryType": "NewTicket", "CreateTime": "2025-02-19 12:04:08", "QueueID": 181, "StateID": 11, "Name": "%%2025021936000010%%NOC - TRIAGEM%%Medio%%Pendente%%69927"},
            ],
        }
        # Pre-seed an existing MySQL-era ticket + event to verify ZERO duplication!
        pre_ticket = OTRSTicket.objects.create(
            external_id=105823, ticket_number="2026122136000761", title="old",
            queue_external_id=107, queue_name="NOC - ATACADO",
            external_state_id=10, external_state_name="em atendimento", business_status="OPEN",
            is_present_in_queue=True,
        )
        OTRSTicketEvent.objects.create(
            external_id=9144887, ticket=pre_ticket, event_type="NewTicket",
            occurred_at=datetime(2026, 12, 21, 20, 20, 12, tzinfo=dt_timezone.utc),
            queue_external_id=107, queue_name="NOC - ATACADO",
            external_state_id=10, external_state_name="em atendimento", business_status="OPEN",
        )

        opener = _FakeServiceUpOpener(tickets=[t1, t2, t3], histories=histories)
        client = ServiceUpClient(
            base_url="https://suporte.example/otrs/nph-genericinterface.pl/Webservice",
            username="ops", password="secret", opener=opener,
        )
        result = OTRSSyncService(client).run(queue_names=COCKPIT_QUEUE_NAMES, apply=True, force_full_fetch=True)
        self.assertEqual(result["source_mode"], "serviceup_api")
        self.assertEqual(OTRSTicket.objects.filter(is_present_in_queue=True).count(), 3)

        # Verify MySQL-era event 9144887 was preserved without duplication, and only StateUpdate was added!
        t1_events = list(OTRSTicketEvent.objects.filter(ticket__external_id=105823).order_by("occurred_at"))
        self.assertEqual(len(t1_events), 2)
        self.assertEqual(t1_events[0].external_id, 9144887)
        self.assertEqual(t1_events[1].event_type, "StateUpdate")

        # Verify CI relations: t1->6147, t2->(6005, 6147 from history!), t3->(6005 from AtivoRede!)
        self.assertEqual(set(OTRSTicketConfigItem.objects.filter(ticket__external_id=105823, is_present_in_source=True).values_list("config_item_id", flat=True)), {"6147"})
        self.assertEqual(set(OTRSTicketConfigItem.objects.filter(ticket__external_id=98573, is_present_in_source=True).values_list("config_item_id", flat=True)), {"6005", "6147"})
        self.assertEqual(set(OTRSTicketConfigItem.objects.filter(ticket__external_id=69927, is_present_in_source=True).values_list("config_item_id", flat=True)), {"6005"})

        # Verify second FULL run is idempotent (0 new events)
        OTRSSyncService(client).run(queue_names=COCKPIT_QUEUE_NAMES, apply=True, force_full_fetch=True)
        self.assertEqual(OTRSTicketEvent.objects.filter(ticket__external_id=105823).count(), 2)

        # Verify Backlog History rebuild via API works cleanly (full + incremental)
        bh_full = sync_history(client, full_rebuild=True)
        self.assertGreaterEqual(bh_full["tickets"], 2)
        self.assertTrue(OTRSBacklogHistory.objects.filter(queue_name=NOC_HISTORY_SCOPE).exists())
        bh_inc = sync_history(client, full_rebuild=False)
        self.assertTrue(bh_inc["incremental"])


class ConsumersApiCompatibilityTests(TestCase):
    def test_pbroker_locator_and_penalty_lookup_via_serviceup_api(self):
        now = timezone.now()
        t_pb = _sample_ticket(
            200100, tn="2026122336000999",
            title="SOLICITACAO CLARO - REC: 9876543 - BL12345",
            created=(timezone.localtime(now)).strftime("%Y-%m-%d %H:%M:%S"),
            articles=[{
                "ArticleID": 55001,
                "Subject": "ABERTURA REC: 9876543",
                "From": "noc@grupoarion.com.br",
                "Body": "Rec ID 9876543 circuito BL12345",
            }],
        )
        opener = _FakeServiceUpOpener(tickets=[t_pb])
        client = ServiceUpClient(
            base_url="https://suporte.example/otrs/nph-genericinterface.pl/Webservice",
            username="ops", password="secret", opener=opener,
        )
        rec = ClaroPBrokerRecord.objects.create(
            rec_id="9876543",
            operator_designation="BL12345",
            state=ClaroPBrokerState.EMAIL_SENT,
            email_sent_at=now,
        )
        outcome = locate_otrs_ticket_for_record(
            rec, otrs_client=client, simulation_mode=False, now=now + timedelta(minutes=2),
        )
        self.assertEqual(outcome["status"], "located")
        self.assertEqual(outcome["ticket_number"], "2026122336000999")

        # Relatórios penalty lookup via ServiceUpClient
        res = lookup_general_otrs([{"identifier": "2026122336000999"}], client=client)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["number"], "2026122336000999")


class UnifiedIntegrationCenterViewsTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.admin = User.objects.create_user(username="svc_admin", password="StrongPassword123!")
        perms = Permission.objects.filter(
            content_type__app_label="configuracoes",
            codename__in=("view_integrations", "manage_integrations", "run_integrations", "inspect_integrations"),
        )
        self.admin.user_permissions.set(perms)
        self.client.force_login(self.admin)

    def test_home_and_unified_serviceup_detail_pages(self):
        home_resp = self.client.get(reverse("configuracoes:integracoes:home"))
        self.assertEqual(home_resp.status_code, 200)
        self.assertContains(home_resp, "ServiceUp — CMDB e OTRS")
        self.assertNotContains(home_resp, "MySQL · conexão somente leitura")

        for route_name in ("serviceup", "cmdb", "otrs"):
            resp = self.client.get(reverse(f"configuracoes:integracoes:{route_name}"))
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "ServiceUp — CMDB e OTRS")
            self.assertContains(resp, "Testar CMDB")
            self.assertContains(resp, "Testar OTRS")

        # Legacy SQL schema route redirects cleanly
        schema_resp = self.client.get(reverse("configuracoes:integracoes:otrs-schema"))
        self.assertEqual(schema_resp.status_code, 302)

    @patch("aplicativos.integracoes.views.get_secret_protector")
    def test_save_unified_configuration_scrubs_legacy_sql_keys(self, protector_mock):
        protector_mock.return_value.protect.return_value = "ENC-NEW"
        Integration.objects.create(
            key=Integration.Key.OTRS,
            name="OTRS MySQL",
            config={"host": "200.174.198.133", "port": 3306, "database": "otrs", "allow_insecure_remote": True},
        )
        resp = self.client.post(
            reverse("configuracoes:integracoes:save-config", args=["cmdb"]),
            {
                "base_url": "https://suporte.grupoarion.com.br/otrs/nph-genericinterface.pl/Webservice",
                "username": "ops@grupoarion.com.br",
                "password": "my-secret-password",
                "timeout": 20,
                "verify_tls": "on",
                "batch_size": 50,
                "otrs_batch_size": 50,
                "otrs_history_batch_size": 30,
            },
        )
        self.assertEqual(resp.status_code, 302)
        cmdb = Integration.objects.get(key=Integration.Key.CMDB)
        otrs = Integration.objects.get(key=Integration.Key.OTRS)
        self.assertEqual(cmdb.secret_ciphertext, "ENC-NEW")
        self.assertEqual(otrs.secret_ciphertext, "")
        self.assertNotIn("host", otrs.config)
        self.assertNotIn("allow_insecure_remote", otrs.config)
        self.assertEqual(otrs.config.get("transport"), "serviceup_api")
