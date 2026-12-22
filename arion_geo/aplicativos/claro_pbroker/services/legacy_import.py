"""Idempotent, read-only legacy ARION Broker SQLite importer for Claro PBroker.

Safety invariants:
- Opens source SQLite strictly read-only (?mode=ro).
- Rejects secondary backup snapshots (db.sqlite33).
- Imports ONLY core_broker_ticketrec and comunicacao_configemailprojeto.
- NEVER imports auth_user, passwords, sessions, tokens, cookies, or .env.
- Marks all imported RECs with is_historical_import=True so they NEVER enter
  the automatic Worker queue or trigger emails/Claro registrations.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path
import sqlite3
from typing import Any

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..clients.claro_portal import TZ_BRASIL
from ..models import (
    ClaroPBrokerEmailConfig,
    ClaroPBrokerEvent,
    ClaroPBrokerOrigin,
    ClaroPBrokerProject,
    ClaroPBrokerRecord,
    ClaroPBrokerState,
)
from .normalization import CLARO_OPERATOR_NAME, canonical_name_for_project_code

LEGACY_STATUS_MAP = {
    "REGISTRADO": ClaroPBrokerState.REGISTERED,
    "ERRO_OTRS": ClaroPBrokerState.NEEDS_INTERVENTION,
    "ENVIADO": ClaroPBrokerState.EMAIL_SENT,
    "NOVO": ClaroPBrokerState.AWAITING_CONFIRMATION,
    "REVISAO": ClaroPBrokerState.AWAITING_CONFIRMATION,
}

LEGACY_PROJECT_CODES = {choice[0] for choice in ClaroPBrokerProject.choices}

IGNORED_LEGACY_TABLES = (
    "auth_user",
    "autenticacao_userpreference",
    "django_session",
    "django_apscheduler_djangojob",
    "django_apscheduler_djangojobexecution",
    "core_broker_configuracaorobo",
)


def _parse_legacy_dt(value: Any) -> datetime | None:
    if value is None or not str(value).strip():
        return None
    raw = str(value).strip()
    dt = parse_datetime(raw)
    if dt is None:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    if timezone.is_naive(dt):
        return dt.replace(tzinfo=TZ_BRASIL)
    return dt


def _map_origin(raw: str) -> str:
    val = str(raw or "").strip().upper()
    if val == "AUTOMATICA":
        return ClaroPBrokerOrigin.AUTOMATIC
    if val == "MANUAL":
        return ClaroPBrokerOrigin.MANUAL
    return ClaroPBrokerOrigin.LEGACY_IMPORT


def inspect_and_import_legacy_sqlite(
    source_path: str | Path,
    *,
    apply: bool = False,
    import_email_configs: bool = True,
) -> dict[str, Any]:
    """Inspect legacy SQLite and optionally import historical records idempotently."""
    path = Path(source_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Banco legado não encontrado: {path}")
    if path.name.casefold().endswith(".sqlite33") or "sqlite33" in path.name.casefold():
        raise ValueError("Arquivo de backup secundário (db.sqlite33) rejeitado para evitar duplicidade.")

    uri = f"file:{path.as_posix()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "core_broker_ticketrec" not in tables:
            raise ValueError("Tabela obrigatória core_broker_ticketrec ausente no SQLite informado.")

        rec_rows = conn.execute(
            """
            SELECT id, rec_id, designacao_claro, bl_dados, cliente,
                   chamado_operadora, ticket_otrs,
                   data_abertura_portal, data_registro_operadora, data_atualizacao_portal,
                   projeto, status_interface, status_equip, sintoma,
                   status_envio, data_coleta, data_envio,
                   origem_coleta, origem_envio, coletado_por, enviado_por
            FROM core_broker_ticketrec
            ORDER BY id ASC
            """
        ).fetchall()

        email_rows = []
        if import_email_configs and "comunicacao_configemailprojeto" in tables:
            email_rows = conn.execute(
                """
                SELECT projeto, destinatarios, cc, ativo
                FROM comunicacao_configemailprojeto
                ORDER BY projeto ASC
                """
            ).fetchall()
    finally:
        conn.close()

    status_counts = Counter()
    project_counts = Counter()
    existing_rec_ids = set(ClaroPBrokerRecord.objects.values_list("rec_id", flat=True))
    existing_email_projects = set(ClaroPBrokerEmailConfig.objects.values_list("project_code", flat=True))

    recs_to_create = 0
    recs_skipped_existing = 0
    emails_to_create = 0
    emails_to_update = 0

    for row in rec_rows:
        rec_id = str(row["rec_id"] or "").strip()
        if not rec_id:
            continue
        status_counts[str(row["status_envio"] or "")] += 1
        project_counts[str(row["projeto"] or "DIVERSOS")] += 1
        if rec_id in existing_rec_ids:
            recs_skipped_existing += 1
        else:
            recs_to_create += 1

    for erow in email_rows:
        pcode = str(erow["projeto"] or "").strip().upper()
        if pcode not in LEGACY_PROJECT_CODES:
            continue
        if pcode in existing_email_projects:
            emails_to_update += 1
        else:
            emails_to_create += 1

    report: dict[str, Any] = {
        "mode": "apply" if apply else "dry_run",
        "source_file": path.name,
        "source_recs_total": len(rec_rows),
        "source_email_configs_total": len(email_rows),
        "source_status_distribution": dict(sorted(status_counts.items())),
        "source_project_distribution": dict(sorted(project_counts.items())),
        "recs_would_create": recs_to_create,
        "recs_already_present": recs_skipped_existing,
        "recs_created": 0,
        "email_configs_created": 0,
        "email_configs_updated": 0,
        "email_configs_would_create": emails_to_create,
        "email_configs_would_update": emails_to_update,
        "ignored_sensitive_tables": list(IGNORED_LEGACY_TABLES),
        "automation_triggered": False,
    }

    if not apply:
        return report

    with transaction.atomic():
        for erow in email_rows:
            pcode = str(erow["projeto"] or "").strip().upper()
            if pcode not in LEGACY_PROJECT_CODES:
                continue
            canonical = canonical_name_for_project_code(pcode)
            existing_cfg = ClaroPBrokerEmailConfig.objects.filter(project_code=pcode).first()
            if existing_cfg is None:
                ClaroPBrokerEmailConfig.objects.create(
                    project_code=pcode,
                    canonical_project=canonical,
                    recipients=str(erow["destinatarios"] or "").strip(),
                    cc=str(erow["cc"] or "").strip(),
                    active=bool(erow["ativo"]),
                    auto_send_enabled=False,  # Safe default: never auto-send immediately after import
                )
                report["email_configs_created"] += 1
            elif not existing_cfg.recipients and str(erow["destinatarios"] or "").strip():
                existing_cfg.recipients = str(erow["destinatarios"] or "").strip()
                existing_cfg.cc = str(erow["cc"] or "").strip()
                existing_cfg.active = bool(erow["ativo"])
                existing_cfg.save(update_fields=("recipients", "cc", "active", "updated_at"))
                report["email_configs_updated"] += 1

        now = timezone.now()
        for row in rec_rows:
            rec_id = str(row["rec_id"] or "").strip()
            if not rec_id or rec_id in existing_rec_ids:
                continue
            pcode = str(row["projeto"] or "DIVERSOS").strip().upper()
            if pcode not in LEGACY_PROJECT_CODES:
                pcode = ClaroPBrokerProject.DIVERSOS
            canonical = canonical_name_for_project_code(pcode)
            legacy_status = str(row["status_envio"] or "").strip().upper()
            mapped_state = LEGACY_STATUS_MAP.get(legacy_status, ClaroPBrokerState.AWAITING_CONFIRMATION)
            collected_at = _parse_legacy_dt(row["data_coleta"]) or now
            email_sent_at = _parse_legacy_dt(row["data_envio"])
            registered_at = email_sent_at if mapped_state == ClaroPBrokerState.REGISTERED else None

            rec = ClaroPBrokerRecord.objects.create(
                rec_id=rec_id[:40],
                recovery_number=rec_id[:40],
                client_raw=str(row["cliente"] or "").strip()[:150],
                claro_designation=str(row["designacao_claro"] or "").strip()[:150],
                operator_designation=str(row["bl_dados"] or "").strip()[:150],
                symptom=str(row["sintoma"] or ""),
                interface_status=str(row["status_interface"] or "").strip()[:40],
                equipment_status=str(row["status_equip"] or "").strip()[:40],
                operator_ticket_external=str(row["chamado_operadora"] or "").strip()[:80],
                portal_opened_at=_parse_legacy_dt(row["data_abertura_portal"]),
                operator_registered_at=_parse_legacy_dt(row["data_registro_operadora"]),
                portal_updated_at=_parse_legacy_dt(row["data_atualizacao_portal"]),
                operator_name=CLARO_OPERATOR_NAME,
                project_code=pcode,
                canonical_project=canonical,
                state=mapped_state,
                otrs_ticket_number=str(row["ticket_otrs"] or "").strip()[:40],
                collected_at=collected_at,
                email_sent_at=email_sent_at,
                registered_at=registered_at,
                origin_collect=_map_origin(row["origem_coleta"]),
                origin_send=_map_origin(row["origem_envio"]) if row["origem_envio"] else "",
                collected_by_label=str(row["coletado_por"] or "").strip()[:150],
                sent_by_label=str(row["enviado_por"] or "").strip()[:150],
                last_error=(
                    "Registro legado em ERRO_OTRS importado para revisão histórica."
                    if legacy_status == "ERRO_OTRS"
                    else ""
                ),
                last_error_code="legacy_erro_otrs" if legacy_status == "ERRO_OTRS" else "",
                legacy_source="arion_broker",
                legacy_id=int(row["id"]),
                is_historical_import=True,
            )
            ClaroPBrokerEvent.objects.create(
                record=rec,
                previous_state="",
                new_state=mapped_state,
                action="LEGACY_IMPORTED",
                actor_label="importador_legado",
                justification=f"Importado do ARION Broker (legacy_id={row['id']}, status_legado={legacy_status}).",
                metadata={"legacy_id": int(row["id"]), "legacy_status": legacy_status},
                created_at=collected_at,
            )
            existing_rec_ids.add(rec_id)
            report["recs_created"] += 1

    return report
