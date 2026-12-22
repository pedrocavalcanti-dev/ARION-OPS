from datetime import date, datetime, timezone as utc
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from .models import CancellationProcess, ISPTreatment, LegacyCancellationReference
from .services.presentation import prepare_rows
from .services.workflow import act_on_process


@override_settings(TIME_ZONE="America/Sao_Paulo", ALLOWED_HOSTS=["testserver"])
class CompletionDateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = get_user_model().objects.create_superuser(
            "cancellation-date-regression", "dates@example.test", "test-only-password")

    def setUp(self):
        self.client.force_login(self.user)
        self.completed = datetime(2026, 11, 26, 1, 30, tzinfo=utc.utc)

    def process(self, *, stage="COMPLETED", completed=True, effective=None, historical=None):
        process = CancellationProcess.objects.create(origin="ARIONBROKER", ticket_number="2026111236000163",
            stage=stage, completed_at=self.completed if completed else None, owner=self.user)
        ISPTreatment.objects.create(process=process, effective_date=effective)
        if historical is not None:
            LegacyCancellationReference.objects.create(process=process, source="date-regression",
                entity="cancelamento", legacy_pk=str(process.pk), source_data={"data_cancelamento_confirmado": historical})
        return process

    def presented(self, process):
        row = CancellationProcess.objects.select_related("treatment", "intake").get(pk=process.pk)
        return prepare_rows([row], self.user)[0]

    def test_completing_without_isp_date_displays_recorded_local_closure_in_list_and_detail(self):
        process = self.process(stage="REQUEST", completed=False)
        request = RequestFactory().post("/cancelamentos/")
        request.user = self.user
        # The existing explicit exception approval remains mandatory without ISP confirmation.
        with patch("aplicativos.cancelamentos.services.workflow.timezone.now", return_value=self.completed):
            act_on_process(request=request, pk=process.pk, action="complete", data={
                "revision": process.revision, "exception_reason": "Conclusao excepcional autorizada para o teste."})
        process.refresh_from_db()
        self.assertEqual(process.completed_at, self.completed)
        row = self.presented(process)
        self.assertEqual(row.table_cancellation, date(2026, 11, 25))
        self.assertTrue(row.cancellation_from_completion)
        self.assertIsNone(row.table_effective)
        self.assertIsNone(row.treatment.effective_date)
        response = self.client.get(reverse("cancelamentos:index"), {"tab": "completed"})
        self.assertContains(response, '<td title="Data da conclusão registrada; data efetiva do ISP não informada.">25/11/2026</td>')
        response = self.client.get(reverse("cancelamentos:detail", args=(process.pk,)))
        self.assertContains(response, "Data da conclusão registrada; data efetiva do ISP não informada.")
        self.assertContains(response, "25/11/2026")

    def test_existing_completion_is_shown_without_backfill_or_changing_history(self):
        process = self.process()
        before = (process.revision, process.updated_at, process.events.count())
        with patch("aplicativos.cancelamentos.services.presentation.timezone.now",
                   return_value=datetime(2026, 12, 1, tzinfo=utc.utc)):
            self.assertEqual(self.presented(process).table_cancellation, date(2026, 11, 25))
        process.refresh_from_db()
        self.assertEqual((process.revision, process.updated_at, process.events.count()), before)
        self.assertEqual(process.completed_at, self.completed)
        self.assertIsNone(process.treatment.effective_date)

    def test_explicit_isp_date_takes_priority_over_completion_and_history(self):
        process = self.process(effective=date(2026, 11, 10), historical="2026-11-11")
        row = self.presented(process)
        self.assertEqual(row.table_cancellation, date(2026, 11, 10))
        self.assertFalse(row.cancellation_from_completion)

    def test_valid_historical_cancellation_date_is_preserved(self):
        process = self.process(historical="2026-11-09")
        row = self.presented(process)
        self.assertEqual(row.table_cancellation, date(2026, 11, 9))
        self.assertFalse(row.cancellation_from_completion)
        self.assertEqual(process.legacy_references.get().source_data, {"data_cancelamento_confirmado": "2026-11-09"})

    def test_missing_completion_or_non_completed_stage_never_invents_a_date(self):
        process = self.process(completed=False)
        self.assertIsNone(self.presented(process).table_cancellation)
        process.stage, process.completed_at = "REQUEST", self.completed
        process.save()
        row = self.presented(process)
        self.assertIsNone(row.table_cancellation)
        self.assertFalse(row.cancellation_from_completion)

    def test_invalid_historical_effective_date_remains_flagged_for_review(self):
        process = self.process(historical="0026-11-09")
        row = self.presented(process)
        self.assertIsNone(row.table_cancellation)
        self.assertTrue(row.effective_review)
        self.assertFalse(row.cancellation_from_completion)
