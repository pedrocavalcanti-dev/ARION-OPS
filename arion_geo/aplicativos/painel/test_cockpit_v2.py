"""Focused Cockpit 2.0 tests: backlog ledger math, historical navigation, smart search, Data Scope, calendar, and parity."""
from datetime import date, datetime, time, timedelta, timezone as dt_tz
import json
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from aplicativos.base_links.models import Operadora, Projeto
from aplicativos.configuracoes.access_control import GROUP_SYSTEM_ADMIN, bootstrap_access
from aplicativos.configuracoes.models import GroupDataScope
from aplicativos.integracoes.models import (
    CMDBLinkMirror,
    CMDBOperatorMirror,
    OTRSBacklogHistory,
    OTRSBacklogInterval,
    OTRSTicket,
    OTRSTicketConfigItem,
    OTRSTicketEvent,
)
from aplicativos.integracoes.otrs_queues import NOC_HISTORY_SCOPE, NOC_QUEUE_NAME, NOC_QUEUE_NAMES
NOC_TRIAGEM_QUEUE_NAME = next(q for q in NOC_QUEUE_NAMES if q != NOC_QUEUE_NAME)
from aplicativos.integracoes.services.analytics import LinkQueryService
from aplicativos.painel.services.analytics import AnalyticsQueryService, DashboardAnalyticsService, _date_boundaries, _operational_buckets
from aplicativos.painel.services.backlog_history import reconstructed_backlog, reconstructed_day_detail


TZ = ZoneInfo("America/Sao_Paulo")


def local_utc(y, m, d, hh=10, mm=0, ss=0):
    return datetime(y, m, d, hh, mm, ss, tzinfo=TZ).astimezone(dt_tz.utc)


class CockpitV2BacklogLedgerTests(TestCase):
    """Verify exact backlog stock identity: final = initial + entries - exits."""

    def setUp(self):
        bootstrap_access()
        self.user = get_user_model().objects.create_superuser("cockpit2_admin", "c2@arion.local", "StrongPass123!")
        self.coverage = OTRSBacklogHistory.objects.create(
            queue_name=NOC_HISTORY_SCOPE,
            earliest_at=local_utc(2024, 1, 1, 0, 0),
            through=local_utc(2026, 12, 22, 18, 0),
            ticket_count=100,
        )
        self._ev_seq = 1

    def _add_ticket(self, ext_id, created_at, *, status="OPEN", queue=NOC_QUEUE_NAME, link=None):
        t = OTRSTicket.objects.create(
            external_id=ext_id,
            ticket_number=f"2026{ext_id:06d}",
            title=f"Ticket {ext_id}",
            queue_external_id=107,
            queue_name=queue,
            external_state_id=1,
            external_state_name=status.lower(),
            business_status=status,
            is_business_open=status in {"OPEN", "PENDING", "SCHEDULED"},
            source_created_at=created_at,
            resolved_at=created_at + timedelta(hours=1) if status == "RESOLVED" else None,
            terminal_state_at=created_at + timedelta(hours=1) if status in {"RESOLVED", "CANCELED"} else None,
            is_present_in_queue=True,
        )
        if link is not None:
            OTRSTicketConfigItem.objects.create(
                ticket=t,
                config_item_id=link.source_config_item_id,
                cmdb_link=link,
                is_present_in_source=True,
            )
        return t

    def _add_interval(self, ext_id, created_at, start_at, end_at, *, status="OPEN", queue=NOC_QUEUE_NAME, known=True):
        return OTRSBacklogInterval.objects.create(
            coverage=self.coverage,
            ticket_external_id=ext_id,
            source_event_id=self._ev_seq,
            source_created_at=created_at,
            started_at=start_at,
            ended_at=end_at,
            known=known,
            business_status=status if known else "",
            external_state_name=status.lower() if known else "",
            queue_name=queue if known else "",
            responsibility="PROCEDENTE" if known else "",
        )

    def _add_event(self, ticket, occurred_at, event_type, status, queue=NOC_QUEUE_NAME):
        self._ev_seq += 1
        return OTRSTicketEvent.objects.create(
            ticket=ticket,
            external_id=self._ev_seq,
            event_type=event_type,
            occurred_at=occurred_at,
            queue_external_id=107,
            queue_name=queue,
            external_state_id=1,
            business_status=status,
            external_state_name=status.lower(),
        )

    def _ledger_for(self, start_d, end_d, filters=None, user=None, now=None):
        u = user or self.user
        start_at, end_at = _date_boundaries(start_d, end_d)
        _, buckets = _operational_buckets(start_d, end_d)
        return reconstructed_backlog(
            user=u,
            links=LinkQueryService.base(u),
            filters=filters or {},
            buckets=buckets,
            period_start=start_at,
            period_end=end_at,
            apply_filters=AnalyticsQueryService._apply_filters,
            now=now or self.coverage.through,
        )

    def test_mandatory_regression_25_initial_40_new_48_resolved_equals_17(self):
        day = date(2026, 6, 15)
        next_day = date(2026, 6, 16)
        day_end_through = self.coverage.through

        # 25 tickets pending at start of day (opened day before)
        for i in range(1, 26):
            created = local_utc(2026, 6, 14, 15, 0)
            t = self._add_ticket(i, created, status="RESOLVED" if i <= 20 else "OPEN")
            self._add_event(t, created, "NewTicket", "OPEN")
            if i <= 20:
                resolved_at = local_utc(2026, 6, 15, 11, i % 59)
                self._add_interval(i, created, created, resolved_at)
                self._add_event(t, resolved_at, "StateUpdate", "RESOLVED")
            else:
                self._add_interval(i, created, created, day_end_through)

        # 40 new eligible tickets during day; 28 of them resolved same day (total resolved = 20 + 28 = 48)
        for j in range(1, 41):
            ext_id = 100 + j
            created = local_utc(2026, 6, 15, 9, j % 59)
            resolved_same_day = j <= 28
            t = self._add_ticket(ext_id, created, status="RESOLVED" if resolved_same_day else "OPEN")
            self._add_event(t, created, "NewTicket", "OPEN")
            if resolved_same_day:
                resolved_at = local_utc(2026, 6, 15, 16, j % 59)
                self._add_interval(ext_id, created, created, resolved_at)
                self._add_event(t, resolved_at, "StateUpdate", "RESOLVED")
            else:
                self._add_interval(ext_id, created, created, day_end_through)

        res_day = self._ledger_for(day, day)
        ledger = res_day["period_ledger"]
        self.assertEqual(ledger["backlog_initial"], 25)
        self.assertEqual(ledger["entries_new"], 40)
        self.assertEqual(ledger["entries_reopened"], 0)
        self.assertEqual(ledger["entries_transfer_in"], 0)
        self.assertEqual(ledger["exits_resolved"], 48)
        self.assertEqual(ledger["exits_canceled"], 0)
        self.assertEqual(ledger["exits_transfer_out"], 0)
        self.assertEqual(ledger["backlog_final"], 17)
        self.assertEqual(ledger["backlog_delta"], -8)
        self.assertTrue(ledger["reconciled"])

        # Next day MUST receive exact closing backlog of previous day (17)
        res_next = self._ledger_for(next_day, next_day)
        self.assertEqual(res_next["period_ledger"]["backlog_initial"], 17)

    def test_reopening_cancellation_queue_transfer_and_simultaneous_events(self):
        day = date(2026, 7, 10)
        # 1. Reopened ticket: created & resolved July 9, reopened July 10 and stays open
        c1 = local_utc(2026, 7, 9, 10, 0)
        r1 = local_utc(2026, 7, 9, 14, 0)
        reopen1 = local_utc(2026, 7, 10, 10, 0)
        t1 = self._add_ticket(201, c1, status="OPEN")
        self._add_event(t1, c1, "NewTicket", "OPEN")
        self._add_event(t1, r1, "StateUpdate", "RESOLVED")
        self._add_event(t1, reopen1, "StateUpdate", "OPEN")
        self._add_interval(201, c1, c1, r1)
        self._add_interval(201, c1, reopen1, self.coverage.through)

        # 2. Canceled ticket: open at start of July 10, canceled at 12:00
        c2 = local_utc(2026, 7, 9, 11, 0)
        canc2 = local_utc(2026, 7, 10, 12, 0)
        t2 = self._add_ticket(202, c2, status="CANCELED")
        self._add_event(t2, c2, "NewTicket", "OPEN")
        self._add_event(t2, canc2, "StateUpdate", "CANCELED")
        self._add_interval(202, c2, c2, canc2)

        # 3. Queue transfer IN from external queue (created July 9 in OTHER_QUEUE, moved into NOC July 10)
        c3 = local_utc(2026, 7, 9, 8, 0)
        mv3 = local_utc(2026, 7, 10, 11, 0)
        t3 = self._add_ticket(203, c3, status="OPEN")
        self._add_event(t3, c3, "NewTicket", "OPEN", queue="COMERCIAL")
        self._add_event(t3, mv3, "Move", "OPEN", queue=NOC_QUEUE_NAME)
        self._add_interval(203, c3, mv3, self.coverage.through)

        # 4. Queue transfer OUT to external queue while OPEN
        c4 = local_utc(2026, 7, 9, 9, 0)
        mv4 = local_utc(2026, 7, 10, 13, 0)
        t4 = self._add_ticket(204, c4, status="OPEN", queue="COMERCIAL")
        self._add_event(t4, c4, "NewTicket", "OPEN", queue=NOC_QUEUE_NAME)
        self._add_event(t4, mv4, "Move", "OPEN", queue="COMERCIAL")
        self._add_interval(204, c4, c4, mv4)

        # 5. Simultaneous Move + StateUpdate -> RESOLVED (must count ONCE as resolved, NOT double-counted!)
        c5 = local_utc(2026, 7, 9, 9, 30)
        sim5 = local_utc(2026, 7, 10, 14, 0)
        t5 = self._add_ticket(205, c5, status="RESOLVED", queue="COMERCIAL")
        self._add_event(t5, c5, "NewTicket", "OPEN", queue=NOC_QUEUE_NAME)
        self._add_event(t5, sim5, "Move", "RESOLVED", queue="COMERCIAL")
        self._add_event(t5, sim5, "StateUpdate", "RESOLVED", queue="COMERCIAL")
        self._add_interval(205, c5, c5, sim5)

        # 6. Multiple cycles on the SAME ticket on July 10: created -> resolved -> reopened -> resolved
        c6 = local_utc(2026, 7, 10, 8, 0)
        r6a = local_utc(2026, 7, 10, 9, 0)
        re6 = local_utc(2026, 7, 10, 10, 0)
        r6b = local_utc(2026, 7, 10, 15, 0)
        t6 = self._add_ticket(206, c6, status="RESOLVED")
        self._add_event(t6, c6, "NewTicket", "OPEN")
        self._add_event(t6, r6a, "StateUpdate", "RESOLVED")
        self._add_event(t6, re6, "StateUpdate", "OPEN")
        self._add_event(t6, r6b, "StateUpdate", "RESOLVED")
        self._add_interval(206, c6, c6, r6a)
        self._add_interval(206, c6, re6, r6b)

        ledger = self._ledger_for(day, day)["period_ledger"]
        # Initial: t2, t4, t5 = 3
        self.assertEqual(ledger["backlog_initial"], 3)
        # Entries: new=1 (t6), reopened=2 (t1 + t6 second cycle), transfer_in=1 (t3) -> total=4
        self.assertEqual(ledger["entries_new"], 1)
        self.assertEqual(ledger["entries_reopened"], 2)
        self.assertEqual(ledger["entries_transfer_in"], 1)
        self.assertEqual(ledger["entries_total"], 4)
        # Exits: resolved=3 (t5 once + t6 twice), canceled=1 (t2), transfer_out=1 (t4) -> total=5
        self.assertEqual(ledger["exits_resolved"], 3)
        self.assertEqual(ledger["exits_canceled"], 1)
        self.assertEqual(ledger["exits_transfer_out"], 1)
        self.assertEqual(ledger["exits_total"], 5)
        # Final: 3 + 4 - 5 = 2 (t1 and t3)
        self.assertEqual(ledger["backlog_final"], 2)
        self.assertTrue(ledger["reconciled"])

    def test_atacado_triagem_transfer_does_not_inflate_unified_noc_backlog(self):
        day = date(2026, 8, 5)
        c = local_utc(2026, 8, 4, 16, 0)
        move_at = local_utc(2026, 8, 5, 10, 0)
        t = self._add_ticket(301, c, status="OPEN", queue=NOC_QUEUE_NAME)
        self._add_event(t, c, "NewTicket", "OPEN", queue=NOC_TRIAGEM_QUEUE_NAME)
        self._add_event(t, move_at, "Move", "OPEN", queue=NOC_QUEUE_NAME)
        # Adjacent intervals across Triagem -> Atacado
        self._add_interval(301, c, c, move_at, queue=NOC_TRIAGEM_QUEUE_NAME)
        self._add_interval(301, c, move_at, self.coverage.through, queue=NOC_QUEUE_NAME)

        # Unified NOC: zero artificial entry/exit!
        unified = self._ledger_for(day, day)["period_ledger"]
        self.assertEqual(unified["backlog_initial"], 1)
        self.assertEqual(unified["entries_total"], 0)
        self.assertEqual(unified["exits_total"], 0)
        self.assertEqual(unified["backlog_final"], 1)

        # Filtered specifically to NOC - ATACADO: counts as 1 transfer_in!
        atacado_only = self._ledger_for(day, day, filters={"queue": NOC_QUEUE_NAME})["period_ledger"]
        self.assertEqual(atacado_only["backlog_initial"], 0)
        self.assertEqual(atacado_only["entries_transfer_in"], 1)
        self.assertEqual(atacado_only["backlog_final"], 1)

    def test_month_and_year_boundary_continuity_and_never_sums_daily_backlogs(self):
        # 2 tickets stay open across Dec 2025 -> Jan 2026
        for ext_id in (401, 402):
            c = local_utc(2025, 12, 20, 14, 0)
            t = self._add_ticket(ext_id, c, status="OPEN")
            self._add_event(t, c, "NewTicket", "OPEN")
            self._add_interval(ext_id, c, c, self.coverage.through)

        dec = self._ledger_for(date(2025, 12, 1), date(2025, 12, 31))["period_ledger"]
        jan = self._ledger_for(date(2026, 1, 1), date(2026, 1, 31))["period_ledger"]
        self.assertEqual(dec["backlog_final"], 2)
        self.assertEqual(jan["backlog_initial"], 2)
        self.assertEqual(jan["backlog_final"], 2)

    def test_incomplete_history_returns_null_not_zero(self):
        # Before coverage earliest_at (2023-05)
        before = self._ledger_for(date(2023, 5, 1), date(2023, 5, 31))["period_ledger"]
        self.assertFalse(before["covered"])
        self.assertIsNone(before["backlog_initial"])
        self.assertIsNone(before["backlog_final"])

        # Unknown interval covering boundary makes stock None (not 0)
        c = local_utc(2026, 4, 1, 10, 0)
        self._add_interval(501, c, local_utc(2026, 4, 1, 0, 0), local_utc(2026, 4, 5, 0, 0), known=False)
        gap = self._ledger_for(date(2026, 4, 2), date(2026, 4, 2))["period_ledger"]
        self.assertIsNone(gap["backlog_initial"])
        self.assertIsNone(gap["backlog_final"])
        self.assertGreater(gap["unknown_start"], 0)


class CockpitV2FiltersNavigationAndCalendarTests(TestCase):
    """Verify canonical project filters, smart search, Data Scope, unlimited history, calendar, and Dashboard parity."""

    def setUp(self):
        bootstrap_access()
        self.admin = get_user_model().objects.create_superuser("c2_nav_admin", "c2nav@arion.local", "StrongPass123!")
        self.admin.groups.add(Group.objects.get(name=GROUP_SYSTEM_ADMIN))

        self.isp_claro = CMDBOperatorMirror.objects.create(source_config_item_id="ISP-C2-1", name="Claro Empresas")
        self.isp_vivo = CMDBOperatorMirror.objects.create(source_config_item_id="ISP-C2-2", name="Vivo Fibra")

        # Two raw project spellings for Banco do Brasil ("Banco do Brasil" and "PROJETO BB")
        self.link_bb_1 = CMDBLinkMirror.objects.create(
            source_config_item_id="CI-BB-1",
            name="CLARO - BANCO DO BRASIL - SPO-BB-01",
            designation="SPO-BB-01",
            circuit="CIRC-BB-1001",
            contracting_client="Claro",
            business_project="Banco do Brasil",
            operator=self.isp_claro,
            state="SP",
            city="São Paulo",
        )
        self.link_bb_2 = CMDBLinkMirror.objects.create(
            source_config_item_id="CI-BB-2",
            name="CLARO - PROJETO BB - RJO-BB-02",
            designation="RJO-BB-02",
            circuit="CIRC-BB-1002",
            contracting_client="Claro",
            business_project="PROJETO BB",
            operator=self.isp_claro,
            state="RJ",
            city="Rio de Janeiro",
        )
        self.link_brad = CMDBLinkMirror.objects.create(
            source_config_item_id="CI-BRAD-1",
            name="VIVO - BRADESCO - CWB-BRAD-01",
            designation="CWB-BRAD-01",
            circuit="CIRC-BRAD-2001",
            contracting_client="Vivo",
            business_project="Bradesco",
            operator=self.isp_vivo,
            state="PR",
            city="Curitiba",
        )

        self.coverage = OTRSBacklogHistory.objects.create(
            queue_name=NOC_HISTORY_SCOPE,
            earliest_at=local_utc(2024, 1, 1, 0, 0),
            through=local_utc(2026, 12, 22, 18, 0),
            ticket_count=4,
        )

        # Historical ticket outside 12-month window (June 2024)
        self.t_old = self._make_ticket(7001, "202406150001", local_utc(2024, 6, 15, 11, 0), self.link_bb_1, status="RESOLVED")
        # Recent tickets in Dec 2026 (one Banco do Brasil, one PROJETO BB, one Bradesco/Vivo)
        self.t_bb1 = self._make_ticket(7002, "202612100001", local_utc(2026, 12, 10, 9, 0), self.link_bb_1, status="OPEN")
        self.t_bb2 = self._make_ticket(7003, "202612120002", local_utc(2026, 12, 12, 10, 0), self.link_bb_2, status="RESOLVED")
        self.t_brad = self._make_ticket(7004, "202612150003", local_utc(2026, 12, 15, 14, 0), self.link_brad, status="OPEN")

    def _make_ticket(self, ext_id, number, created_at, link, *, status="OPEN"):
        resolved_at = created_at + timedelta(hours=3) if status == "RESOLVED" else None
        t = OTRSTicket.objects.create(
            external_id=ext_id,
            ticket_number=number,
            title=f"Chamado {number}",
            queue_external_id=107,
            queue_name=NOC_QUEUE_NAME,
            external_state_id=1,
            external_state_name="closed successful" if status == "RESOLVED" else "em atendimento",
            business_status=status,
            is_business_open=status in {"OPEN", "PENDING", "SCHEDULED"},
            source_created_at=created_at,
            resolved_at=resolved_at,
            terminal_state_at=resolved_at,
            is_present_in_queue=True,
        )
        OTRSTicketConfigItem.objects.create(ticket=t, config_item_id=link.source_config_item_id, cmdb_link=link)
        OTRSTicketEvent.objects.create(
            ticket=t, external_id=ext_id * 10 + 1, event_type="NewTicket",
            occurred_at=created_at, queue_external_id=107, queue_name=NOC_QUEUE_NAME,
            external_state_id=1, business_status="OPEN", external_state_name="em atendimento",
        )
        if resolved_at:
            OTRSTicketEvent.objects.create(
                ticket=t, external_id=ext_id * 10 + 2, event_type="StateUpdate",
                occurred_at=resolved_at, queue_external_id=107, queue_name=NOC_QUEUE_NAME,
                external_state_id=2, business_status="RESOLVED", external_state_name="resolvido",
            )
            OTRSBacklogInterval.objects.create(
                coverage=self.coverage, ticket_external_id=ext_id, source_event_id=ext_id * 10 + 1,
                source_created_at=created_at, started_at=created_at, ended_at=resolved_at,
                known=True, business_status="OPEN", queue_name=NOC_QUEUE_NAME, responsibility="PROCEDENTE",
            )
        else:
            OTRSBacklogInterval.objects.create(
                coverage=self.coverage, ticket_external_id=ext_id, source_event_id=ext_id * 10 + 1,
                source_created_at=created_at, started_at=created_at, ended_at=self.coverage.through,
                known=True, business_status="OPEN", queue_name=NOC_QUEUE_NAME, responsibility="PROCEDENTE",
            )
        return t

    def test_canonical_project_normalization_unifies_bb_and_projeto_bb(self):
        svc = AnalyticsQueryService()
        res = svc.query({
            "scope": "support", "metric": "tickets",
            "start": "2026-12-01", "end": "2026-12-22",
            "filters": {"project": "Banco do Brasil"},
        }, user=self.admin)
        # Options must contain ONE canonical "Banco do Brasil", never "PROJETO BB" separately.
        self.assertIn("Banco do Brasil", res["options"]["project"])
        self.assertNotIn("PROJETO BB", res["options"]["project"])
        # Filtering by "Banco do Brasil" matches BOTH t_bb1 ("Banco do Brasil") and t_bb2 ("PROJETO BB").
        self.assertEqual(res["value"], 2)
        self.assertEqual(res["operational"]["backlog_ledger"]["backlog_final"], 1)

    def test_combined_filters_and_smart_search_respect_data_scope(self):
        # Admin combined filter: Bradesco + Vivo + Curitiba
        svc = AnalyticsQueryService()
        res = svc.query({
            "scope": "support", "metric": "tickets",
            "start": "2026-12-01", "end": "2026-12-22",
            "filters": {"project": "Bradesco", "client": "Vivo", "uf": "PR", "city": "Curitiba", "circuit": "CWB-BRAD-01"},
        }, user=self.admin)
        self.assertEqual(res["value"], 1)
        self.assertEqual(res["tickets"][0]["ticket"], "202612150003")

        # Restricted user scoped ONLY to Claro + Banco do Brasil
        restricted = get_user_model().objects.create_user("c2_restricted", password="StrongPass123!")
        group = Group.objects.create(name="Cockpit2 Restricted Claro BB")
        scope = GroupDataScope.objects.create(group=group, mode=GroupDataScope.Mode.CUSTOM)
        scope.allowed_operators.add(Operadora.objects.create(name="Claro", normalized_name="claro"))
        scope.allowed_projects.add(Projeto.objects.create(name="Banco do Brasil", normalized_name="banco do brasil"))
        restricted.groups.add(group)

        # Smart search for "Bradesco" or "Vivo" must return ZERO suggestions for restricted user!
        search_brad = AnalyticsQueryService.search_facets("Bradesco", user=restricted)
        self.assertEqual(search_brad["suggestions"], [])
        search_bb = AnalyticsQueryService.search_facets("BB", user=restricted)
        self.assertTrue(any(s["filter_key"] == "project" and s["value"] == "Banco do Brasil" for s in search_bb["suggestions"]))

        # Querying Bradesco directly as restricted user must return 0
        denied = svc.query({
            "scope": "support", "metric": "tickets",
            "start": "2026-12-01", "end": "2026-12-22",
            "filters": {"project": "Bradesco"},
        }, user=restricted)
        self.assertEqual(denied["value"], 0)
        self.assertNotIn("Bradesco", denied["options"]["project"])

    def test_unlimited_historical_navigation_outside_12_months_and_calendar_metrics(self):
        svc = AnalyticsQueryService()
        # Query window is 2026, but calendar navigates to 2024-06 (> 12 months outside window!)
        res = svc.query({
            "scope": "support", "metric": "tickets",
            "start": "2026-01-01", "end": "2026-12-22",
            "selected_month": "2024-06",
            "calendar_metric": "created",
        }, user=self.admin)
        temporal = res["temporal"]
        self.assertEqual(temporal["selected_month"], "2024-06")
        self.assertEqual(temporal["month_summary"]["total"], 1)
        self.assertIn(2024, temporal["available_years"])
        self.assertEqual(temporal["prev_month"], "2024-05")
        self.assertEqual(temporal["next_month"], "2024-07")

        # Calendar metric = "backlog" on 2026-12 shows future days as "future" (value=None), not 0!
        res_dec = svc.query({
            "scope": "support", "metric": "tickets",
            "start": "2026-12-01", "end": "2026-12-31",
            "selected_month": "2026-12",
            "calendar_metric": "backlog",
        }, user=self.admin)
        days_by_iso = {d["date"]: d for d in res_dec["temporal"]["calendar_days"] if d["inside_month"]}
        self.assertEqual(days_by_iso["2026-12-25"]["day_status"], "future")
        self.assertIsNone(days_by_iso["2026-12-25"]["value"])
        self.assertEqual(days_by_iso["2026-12-10"]["value"], 1)
        self.assertEqual(days_by_iso["2026-12-15"]["value"], 2)
        # Denominator must exclude future days (22 elapsed days in Dec 2026, NOT 31!)
        self.assertLessEqual(res_dec["temporal"]["month_summary"]["average_denominator_days"], 22)

    def test_day_detail_endpoint_search_endpoint_and_dashboard_parity(self):
        self.client.force_login(self.admin)

        # Dashboard vs Cockpit parity on Dec 2026
        dash = DashboardAnalyticsService.build(user=self.admin, start=date(2026, 12, 1), end=date(2026, 12, 22))
        cockpit = AnalyticsQueryService().query({
            "scope": "support", "metric": "tickets",
            "start": "2026-12-01", "end": "2026-12-22",
        }, user=self.admin)
        self.assertEqual(dash["calls"], 3)
        self.assertEqual(cockpit["value"], 3)
        self.assertEqual(cockpit["operational"]["period"]["entries"], dash["calls"])

        # /api/analytics/search/
        resp_s = self.client.post(
            reverse("analytics-search"),
            data=json.dumps({"q": "Bradesco", "scope": "support"}),
            content_type="application/json",
        )
        self.assertEqual(resp_s.status_code, 200)
        self.assertTrue(any(s["value"] == "Bradesco" for s in resp_s.json()["suggestions"]))

        # /api/analytics/day-detail/
        resp_d = self.client.post(
            reverse("analytics-day-detail"),
            data=json.dumps({"date": "2026-12-12", "scope": "support", "filters": {}}),
            content_type="application/json",
        )
        self.assertEqual(resp_d.status_code, 200)
        dd = resp_d.json()
        self.assertEqual(dd["ledger"]["backlog_initial"], 1)  # t_bb1 from Dec 10
        self.assertEqual(dd["ledger"]["entries_new"], 1)      # t_bb2 created Dec 12
        self.assertEqual(dd["ledger"]["exits_resolved"], 1)   # t_bb2 resolved Dec 12
        self.assertEqual(dd["ledger"]["backlog_final"], 1)
        self.assertTrue(dd["ledger"]["reconciled"])
        self.assertGreaterEqual(dd["ticket_total"], 1)

        # /api/analytics/saved-views/ accepts new Cockpit 2.0 configuration fields
        resp_sv = self.client.post(
            reverse("analytics-saved-views"),
            data=json.dumps({
                "action": "save",
                "name": "Bradesco Dezembro",
                "configuration": {
                    "scope": "support",
                    "metric": "tickets",
                    "group_by": "project",
                    "start": "2026-12-01",
                    "end": "2026-12-22",
                    "selected_month": "2026-12",
                    "calendar_metric": "backlog",
                    "include_cancelled": True,
                    "include_improcedente": True,
                    "filters": {"project": "Bradesco", "client": "Vivo"},
                },
            }),
            content_type="application/json",
        )
        self.assertEqual(resp_sv.status_code, 200)
