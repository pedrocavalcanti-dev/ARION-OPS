"""Read-only OTRS ticket locator for Claro PBroker (replaces legacy Playwright otrs_scraper.py)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
import re
from typing import Any

from django.db import transaction
from django.utils import timezone

from aplicativos.integracoes.clients.factory import configured_otrs_client, otrs_configuration_notice
from aplicativos.integracoes.models import Integration, OTRSTicket

from ..models import ClaroPBrokerRecord, ClaroPBrokerState
from .state_machine import mark_recoverable_or_intervention, record_pbroker_event

DEFAULT_OTRS_WINDOW_MINUTES = 30
PRE_SEND_MARGIN_MINUTES = 5
TICKET_NUMBER_RE = re.compile(r"^\d{10,24}$")


@dataclass(frozen=True)
class OTRSCandidate:
    ticket_id: int | None
    ticket_number: str
    title: str
    queue_name: str
    state_name: str
    created_at: str
    exact_rec_match: bool
    bl_match: bool
    sender_match: bool

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "ticket_number": self.ticket_number,
            "title": self.title[:200],
            "queue_name": self.queue_name[:120],
            "state_name": self.state_name[:80],
            "created_at": self.created_at,
            "exact_rec_match": self.exact_rec_match,
            "bl_match": self.bl_match,
            "sender_match": self.sender_match,
        }


def _contains_exact_rec(text: str, rec_id: str) -> bool:
    if not text or not rec_id:
        return False
    escaped = re.escape(str(rec_id).strip())
    # Match explicit "REC: <id>" (subject/title) or "Rec ID <id>" (official HTML body),
    # with strict token boundaries to prevent partial numeric collisions.
    if re.search(rf"\bREC(?:\s+ID)?\s*[:#-]?\s*{escaped}\b", text, re.IGNORECASE):
        return True
    return False


def _contains_exact_bl(text: str, bl_dados: str) -> bool:
    bl_clean = str(bl_dados or "").strip()
    if not text or not bl_clean:
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(bl_clean)}(?![A-Za-z0-9])", text, re.IGNORECASE))


def evaluate_otrs_candidates(
    rows: list[dict[str, Any]],
    *,
    rec_id: str,
    bl_dados: str = "",
    sender_hint: str = "",
) -> list[OTRSCandidate]:
    """Deduplicate raw OTRS rows by ticket_number and retain only exact REC matches."""
    sender_clean = str(sender_hint or "").strip().casefold()
    by_ticket: dict[str, OTRSCandidate] = {}

    for row in rows or []:
        tn = str(row.get("ticket_number") or row.get("tn") or "").strip()
        if not tn:
            continue
        title = str(row.get("title") or "").strip()
        subject = str(row.get("article_subject") or "").strip()
        body = str(row.get("article_body") or "")
        from_val = str(row.get("article_from") or "").casefold()
        combined = "\n".join(part for part in (title, subject, body) if part)

        exact_rec = _contains_exact_rec(combined, rec_id)
        if not exact_rec:
            continue

        bl_match = _contains_exact_bl(combined, bl_dados) if bl_dados else False
        sender_match = bool(
            (sender_clean and sender_clean in from_val)
            or ("arion" in from_val)
        )
        created_val = row.get("create_time") or row.get("source_created_at")
        if isinstance(created_val, datetime):
            created_str = created_val.isoformat()
        else:
            created_str = str(created_val or "")

        ticket_id_raw = row.get("ticket_id") or row.get("external_id")
        try:
            ticket_id = int(ticket_id_raw) if ticket_id_raw not in (None, "") else None
        except (TypeError, ValueError):
            ticket_id = None

        candidate = OTRSCandidate(
            ticket_id=ticket_id,
            ticket_number=tn,
            title=title,
            queue_name=str(row.get("queue_name") or "").strip(),
            state_name=str(row.get("state_name") or row.get("external_state_name") or "").strip(),
            created_at=created_str,
            exact_rec_match=True,
            bl_match=bl_match,
            sender_match=sender_match,
        )
        existing = by_ticket.get(tn)
        if existing is None or (candidate.bl_match and not existing.bl_match) or (candidate.sender_match and not existing.sender_match):
            by_ticket[tn] = candidate

    candidates = list(by_ticket.values())
    if len(candidates) <= 1:
        return candidates

    # Narrow only if strictly ONE candidate matches exact BL AND sender; otherwise preserve ambiguity!
    strong_bl = [c for c in candidates if c.bl_match]
    if len(strong_bl) == 1:
        return strong_bl
    if strong_bl:
        candidates = strong_bl

    strong_sender = [c for c in candidates if c.sender_match]
    if len(strong_sender) == 1:
        return strong_sender
    return candidates


def _query_local_mirror(rec: ClaroPBrokerRecord, *, since: datetime, until: datetime) -> list[dict[str, Any]]:
    """Read-only lookup on the local OTRSTicket mirror (used in simulation/DEV mode)."""
    qs = OTRSTicket.objects.filter(
        source_created_at__gte=since,
        source_created_at__lte=until,
        title__icontains=rec.rec_id,
    ).order_by("source_created_at", "external_id")[:25]
    return [
        {
            "ticket_id": t.external_id,
            "ticket_number": t.ticket_number,
            "title": t.title,
            "queue_name": t.queue_name,
            "state_name": t.external_state_name,
            "create_time": t.source_created_at,
            "article_subject": t.title,
            "article_from": "arion@local.mirror",
            "article_body": t.title,
        }
        for t in qs
    ]


def locate_otrs_ticket_for_record(
    record: ClaroPBrokerRecord,
    *,
    otrs_client=None,
    window_minutes: int = DEFAULT_OTRS_WINDOW_MINUTES,
    sender_hint: str = "",
    simulation_mode: bool = True,
    now: datetime | None = None,
    run=None,
    actor=None,
) -> dict[str, Any]:
    """Locate the OTRS Ticket# for one REC using read-only OTRS lookup.

    Never selects an ambiguous match blindly. Multiple candidates always route
    to NEEDS_INTERVENTION for human reconciliation.
    """
    current_time = now or timezone.now()
    window_mins = max(5, min(int(window_minutes or DEFAULT_OTRS_WINDOW_MINUTES), 240))
    reference_sent = record.email_sent_at or record.collected_at or current_time
    since = reference_sent - timedelta(minutes=PRE_SEND_MARGIN_MINUTES)
    deadline = reference_sent + timedelta(minutes=window_mins)
    until = min(current_time + timedelta(minutes=2), deadline + timedelta(minutes=2))

    # Do external read-only query OUTSIDE any long DB write transaction!
    if otrs_client is not None:
        raw_rows = otrs_client.find_pbroker_tickets(
            rec_id=record.rec_id,
            since=since,
            until=until,
            limit=25,
        )
    elif simulation_mode:
        raw_rows = _query_local_mirror(record, since=since, until=until)
    else:
        otrs_integration = Integration.objects.filter(key=Integration.Key.OTRS).first()
        notice = otrs_configuration_notice(otrs_integration)
        if notice:
            return {"status": "otrs_not_configured", "message": notice}
        client = configured_otrs_client(otrs_integration)
        raw_rows = client.find_pbroker_tickets(
            rec_id=record.rec_id,
            since=since,
            until=until,
            limit=25,
        )

    candidates = evaluate_otrs_candidates(
        raw_rows,
        rec_id=record.rec_id,
        bl_dados=record.operator_designation,
        sender_hint=sender_hint,
    )

    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
        previous = locked.state

        if len(candidates) == 1:
            chosen = candidates[0]
            locked.otrs_ticket_number = chosen.ticket_number
            locked.otrs_ticket_external_id = chosen.ticket_id
            locked.otrs_queue_name = chosen.queue_name[:200]
            locked.otrs_candidates = [chosen.to_safe_dict()]
            locked.otrs_located_at = current_time
            locked.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
            locked.failed_stage = ClaroPBrokerRecord.FailedStage.NONE
            locked.last_error = ""
            locked.last_error_code = ""
            locked.next_attempt_at = None
            locked.save(update_fields=(
                "otrs_ticket_number",
                "otrs_ticket_external_id",
                "otrs_queue_name",
                "otrs_candidates",
                "otrs_located_at",
                "state",
                "failed_stage",
                "last_error",
                "last_error_code",
                "next_attempt_at",
                "updated_at",
            ))
            record_pbroker_event(
                record=locked,
                action="OTRS_TICKET_LOCATED",
                previous_state=previous,
                new_state=locked.state,
                actor=actor,
                justification=f"Ticket OTRS {chosen.ticket_number} localizado via consulta somente leitura.",
                metadata={
                    "ticket_number": chosen.ticket_number,
                    "ticket_id": chosen.ticket_id,
                    "queue_name": chosen.queue_name,
                    "bl_match": chosen.bl_match,
                    "sender_match": chosen.sender_match,
                },
                run=run,
                audit_description=f"Ticket OTRS {chosen.ticket_number} correlacionado à REC {locked.rec_id}",
            )
            return {"status": "located", "ticket_number": chosen.ticket_number, "record": locked}

        if len(candidates) > 1:
            locked.otrs_candidates = [c.to_safe_dict() for c in candidates[:10]]
            locked.save(update_fields=("otrs_candidates", "updated_at"))
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.OTRS,
                error_message=f"Foram encontrados {len(candidates)} chamados OTRS candidatos; reconciliação humana necessária.",
                error_code="otrs_multiple_candidates",
                force_intervention=True,
                actor=actor,
                run=run,
                metadata={"candidate_numbers": [c.ticket_number for c in candidates[:10]]},
            )
            return {"status": "ambiguous", "candidates": locked.otrs_candidates, "record": locked}

        # Zero candidates found
        if current_time > deadline:
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.OTRS,
                error_message=f"Janela de busca OTRS ({window_mins} min) expirada sem localizar chamado correspondente.",
                error_code="otrs_window_expired",
                force_intervention=True,
                actor=actor,
                run=run,
                metadata={"window_minutes": window_mins},
            )
            return {"status": "expired", "record": locked}

        if locked.state == ClaroPBrokerState.EMAIL_SENT:
            locked.state = ClaroPBrokerState.AWAITING_OTRS_TICKET
            locked.save(update_fields=("state", "updated_at"))
        return {"status": "waiting", "record": locked}
