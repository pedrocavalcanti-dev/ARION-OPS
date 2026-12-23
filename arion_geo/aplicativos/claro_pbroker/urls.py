from django.urls import path

from . import views

app_name = "claro_pbroker"

urlpatterns = [
    path("", views.index, name="index"),
    path("api/summary/", views.summary_api, name="summary-api"),
    path("lote/", views.batch_action, name="batch-action"),
    path("rec/<str:rec_id>/", views.detail, name="detail"),
    path("rec/<str:rec_id>/assumir/", views.assign_owner, name="assign-owner"),
    path("rec/<str:rec_id>/classificar/", views.classify_record, name="classify"),
    path("rec/<str:rec_id>/enviar/", views.approve_and_send, name="approve-send"),
    path("rec/<str:rec_id>/reenviar-email/", views.resend_email_view, name="resend-email"),
    path("rec/<str:rec_id>/registrar/", views.approve_and_register, name="approve-register"),
    path("rec/<str:rec_id>/ticket-otrs/", views.set_manual_ticket, name="set-ticket"),
    path("rec/<str:rec_id>/verificar-otrs/", views.check_otrs_correlation_view, name="check-otrs"),
    path("rec/<str:rec_id>/homologacao-email/", views.send_homologation_email_view, name="homologation-email"),
    path("rec/<str:rec_id>/reprocessar/", views.request_reprocess, name="reprocess"),
    path("rec/<str:rec_id>/descartar/", views.discard_record, name="discard"),
]
