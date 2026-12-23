"""Read-only OTRS ticket locator for Claro PBroker with strict temporal & unequivocal correlation.

Guarantees:
- All timestamps are normalized to UTC internally and formatted in America/Sao_Paulo for display.
- Post-send correlation searches from email_sent_at (with small clock-skew tolerance) up to
  email_sent_at + configurable window (default 30 min).
- Pre-send reconciliation searches with a window compatible with the REC's Claro opening date.
- Cross-checks unique operation ID, exact REC number (never partial), operator designation
  (with divergence detection), title, articles, and ticket opening timestamp.
- Never picks the first or latest candidate blindly; ambiguous, divergent, or unconfirmed
  matches always route to NEEDS_INTERVENTION for human reconciliation.
- Window expiration after email send NEVER auto-resends the email.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone
import re
from typing import Any

from django.db import transaction
from django.utils import timezone

from aplicativos.integracoes.clients.factory import configured_otrs_client, otrs_configuration_notice
from aplicativos.integracoes.models import Integration, OTRSTicket

from ..clients.claro_portal import TZ_BRASIL
from ..models import ClaroPBrokerRecord, ClaroPBrokerState
from .state_machine import mark_recoverable_or_intervention, record_pbroker_event

DEFAULT_OTRS_WINDOW_MINUTES = 30
POST_SEND_CLOCK_SKEW_MINUTES = 2
PRE_SEND_BEFORE_PORTAL_OPEN_MINUTES = 30
PRE_SEND_FALLBACK_HOURS = 24
FUTURE_CLOCK_SKEW_MINUTES = 2
TICKET_NUMBER_RE = re.compile(r"^\d{10,24}$")

# Standard operator designation patterns for divergence detection inside OTRS ticket content
OPERATOR_DESIG_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9._-])(?:BL\d{4,}|BD\d{4,}|CLARO\.[A-Z]{2}\.[A-Z0-9][A-Z0-9_-]{2,})(?![A-Za-z0-9._-])",
    re.IGNORECASE,
)

OTRS_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
)


def normalize_datetime_utc(value: Any, *, default_tz=TZ_BRASIL) -> datetime | None:
    """Convert any aware/naive datetime or string timestamp into an aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = value if timezone.is_aware(value) else value.replace(tzinfo=default_tz)
        return aware.astimezone(dt_timezone.utc)
    cleaned = str(value).strip()
    if not cleaned:
        return None
    try:
        iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        parsed = datetime.fromisoformat(iso_candidate)
        aware = parsed if timezone.is_aware(parsed) else parsed.replace(tzinfo=default_tz)
        return aware.astimezone(dt_timezone.utc)
    except ValueError:
        pass
    for fmt in OTRS_DATETIME_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=default_tz).astimezone(dt_timezone.utc)
        except ValueError:
            continue
    return None


def format_datetime_sp(value: datetime | None) -> str:
    """Format an aware datetime in America/Sao_Paulo for human-facing UI and diagnostics."""
    dt_utc = normalize_datetime_utc(value)
    if dt_utc is None:
        return ""
    return dt_utc.astimezone(TZ_BRASIL).strftime("%d/%m/%Y %H:%M:%S")


def compute_post_send_window(
    record: ClaroPBrokerRecord,
    *,
    window_minutes: int = DEFAULT_OTRS_WINDOW_MINUTES,
    now: datetime | None = None,
) -> tuple[datetime, datetime, datetime]:
    """Return (since_utc, until_utc, deadline_utc) starting from email_sent_at with small clock tolerance."""
    current_utc = normalize_datetime_utc(now or timezone.now())
    assert current_utc is not None
    window_mins = max(5, min(int(window_minutes or DEFAULT_OTRS_WINDOW_MINUTES), 240))
    sent_utc = normalize_datetime_utc(record.email_sent_at or record.collected_at or current_utc)
    assert sent_utc is not None
    since_utc = sent_utc - timedelta(minutes=POST_SEND_CLOCK_SKEW_MINUTES)
    deadline_utc = sent_utc + timedelta(minutes=window_mins)
    until_utc = min(
        current_utc + timedelta(minutes=FUTURE_CLOCK_SKEW_MINUTES),
        deadline_utc + timedelta(minutes=FUTURE_CLOCK_SKEW_MINUTES),
    )
    return since_utc, until_utc, deadline_utc


def compute_pre_send_window(
    record: ClaroPBrokerRecord,
    *,
    now: datetime | None = None,
) -> tuple[datetime, datetime]:
    """Return (since_utc, until_utc) compatible with the REC's Claro opening timestamp."""
    current_utc = normalize_datetime_utc(now or timezone.now())
    assert current_utc is not None
    opened_utc = normalize_datetime_utc(record.portal_opened_at)
    if opened_utc is not None:
        since_utc = opened_utc - timedelta(minutes=PRE_SEND_BEFORE_PORTAL_OPEN_MINUTES)
    else:
        ref_utc = normalize_datetime_utc(record.collected_at or current_utc) or current_utc
        since_utc = ref_utc - timedelta(hours=PRE_SEND_FALLBACK_HOURS)
    until_utc = current_utc + timedelta(minutes=FUTURE_CLOCK_SKEW_MINUTES)
    if since_utc > until_utc:
        since_utc = until_utc - timedelta(hours=1)
    return since_utc, until_utc


@dataclass(frozen=True)
class OTRSCandidate:
    ticket_id: int | None
    ticket_number: str
    title: str
    queue_name: str
    state_name: str
    opened_at_utc: datetime | None
    created_at: str
    created_at_sp: str
    exact_rec_match: bool
    operation_id_match: bool
    bl_match: bool
    bl_conflict: bool
    title_match: bool
    article_match: bool
    sender_match: bool
    within_time_window: bool

    @property
    def is_unequivocal(self) -> bool:
        return bool(
            self.exact_rec_match
            and self.within_time_window
            and not self.bl_conflict
            and (self.operation_id_match or self.bl_match)
        )

    def to_safe_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "ticket_number": self.ticket_number,
            "title": self.title[:200],
            "queue_name": self.queue_name[:120],
            "state_name": self.state_name[:80],
            "created_at": self.created_at,
            "created_at_sp": self.created_at_sp,
            "exact_rec_match": self.exact_rec_match,
            "operation_id_match": self.operation_id_match,
            "bl_match": self.bl_match,
            "bl_conflict": self.bl_conflict,
            "title_match": self.title_match,
            "article_match": self.article_match,
            "sender_match": self.sender_match,
            "within_time_window": self.within_time_window,
            "is_unequivocal": self.is_unequivocal,
        }


def _contains_exact_rec(text: str, rec_id: str) -> bool:
    """Strictly match REC number with token boundaries (never matches partial numeric substrings)."""
    if not text or not rec_id:
        return False
    clean_rec = str(rec_id).strip()
    escaped = re.escape(clean_rec)
    if re.search(
        rf"(?<![A-Za-z0-9])(?:REC(?:\s+ID)?|CI)\s*[:#-]?\s*{escaped}(?![A-Za-z0-9])",
        text,
        re.IGNORECASE,
    ):
        return True
    return False


def _contains_exact_bl(text: str, bl_dados: str) -> bool:
    bl_clean = str(bl_dados or "").strip()
    if not text or not bl_clean:
        return False
    return bool(re.search(rf"(?<![A-Za-z0-9._-]){re.escape(bl_clean)}(?![A-Za-z0-9._-])", text, re.IGNORECASE))


def _contains_exact_operation_id(text: str, operation_id: str, *, rec_id: str = "") -> bool:
    if not text:
        return False
    op_clean = str(operation_id or "").strip()
    if op_clean and not op_clean.endswith("-PREVIEW") and not op_clean.endswith("-HOMOLOG"):
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(op_clean)}(?![A-Za-z0-9_-])", text, re.IGNORECASE):
            return True
    rec_clean = str(rec_id or "").strip()
    if rec_clean:
        canonical_ref = f"ARION-PBK-REC-{rec_clean}"
        if re.search(rf"(?<![A-Za-z0-9_-]){re.escape(canonical_ref)}(?![A-Za-z0-9_-])", text, re.IGNORECASE):
            return True
    return False


def _extract_operator_designations(text: str) -> set[str]:
    if not text:
        return set()
    return {match.group(0).strip().upper() for match in OPERATOR_DESIG_TOKEN_RE.finditer(text)}


def classify_otrs_candidates(
    rows: list[dict[str, Any]],
    *,
    rec_id: str,
    bl_dados: str = "",
    operation_id: str = "",
    sender_hint: str = "",
    since: datetime | None = None,
    until: datetime | None = None,
) -> tuple[str, OTRSCandidate | None, list[OTRSCandidate], str]:
    """Consolidate OTRS rows by ticket_number and determine if an unequivocal match exists.

    Returns (decision, chosen_candidate_or_none, all_candidates, reason_pt_br):
      - "unequivocal": exactly one strictly verified ticket matches.
      - "ambiguous": 2+ competing tickets match (never picks first or latest).
      - "divergent_or_unconfirmed": 1+ tickets mention the REC, but lack corroboration,
        have a conflicting operator designation, or fall outside the expected time window.
      - "none": no ticket matches the exact REC.
    """
    sender_clean = str(sender_hint or "").strip().casefold()
    bl_norm = str(bl_dados or "").strip().upper()
    since_utc = normalize_datetime_utc(since) if since is not None else None
    until_utc = normalize_datetime_utc(until) if until is not None else None

    grouped: dict[str, dict[str, Any]] = {}
    for row in rows or []:
        tn = str(row.get("ticket_number") or row.get("tn") or "").strip()
        if not tn:
            continue
        title = str(row.get("title") or "").strip()
        subject = str(row.get("article_subject") or "").strip()
        body = str(row.get("article_body") or "")
        from_val = str(row.get("article_from") or "").casefold()

        bucket = grouped.setdefault(
            tn,
            {
                "ticket_id": None,
                "ticket_number": tn,
                "title": title,
                "queue_name": str(row.get("queue_name") or "").strip(),
                "state_name": str(row.get("state_name") or row.get("external_state_name") or "").strip(),
                "opened_at_utc": None,
                "title_texts": [],
                "article_texts": [],
                "from_values": [],
            },
        )
        if title and not bucket["title"]:
            bucket["title"] = title
        if row.get("queue_name") and not bucket["queue_name"]:
            bucket["queue_name"] = str(row.get("queue_name") or "").strip()
        if (row.get("state_name") or row.get("external_state_name")) and not bucket["state_name"]:
            bucket["state_name"] = str(row.get("state_name") or row.get("external_state_name") or "").strip()

        ticket_id_raw = row.get("ticket_id") or row.get("external_id")
        if bucket["ticket_id"] is None and ticket_id_raw not in (None, ""):
            try:
                bucket["ticket_id"] = int(ticket_id_raw)
            except (TypeError, ValueError):
                pass

        if bucket["opened_at_utc"] is None:
            bucket["opened_at_utc"] = normalize_datetime_utc(
                row.get("create_time") or row.get("source_created_at")
            )

        if title:
            bucket["title_texts"].append(title)
        if subject:
            bucket["title_texts"].append(subject)
        if body:
            bucket["article_texts"].append(body)
        if from_val:
            bucket["from_values"].append(from_val)

    candidates: list[OTRSCandidate] = []
    for tn, bucket in grouped.items():
        title_combined = "\n".join(bucket["title_texts"])
        article_combined = "\n".join(bucket["article_texts"])
        full_combined = "\n".join(p for p in (title_combined, article_combined) if p)

        rec_in_title = _contains_exact_rec(title_combined, rec_id)
        rec_in_article = _contains_exact_rec(article_combined, rec_id)
        exact_rec = rec_in_title or rec_in_article
        if not exact_rec:
            continue

        op_match = _contains_exact_operation_id(full_combined, operation_id, rec_id=rec_id)
        bl_match = _contains_exact_bl(full_combined, bl_norm) if bl_norm else False
        found_designations = _extract_operator_designations(full_combined)
        bl_conflict = bool(bl_norm and found_designations and (found_designations != {bl_norm}))

        title_match = rec_in_title or (_contains_exact_bl(title_combined, bl_norm) if bl_norm else False)
        article_match = rec_in_article or op_match or (_contains_exact_bl(article_combined, bl_norm) if bl_norm else False)
        sender_match = any(
            (sender_clean and sender_clean in fv) or ("arion" in fv)
            for fv in bucket["from_values"]
        )

        opened_utc = bucket["opened_at_utc"]
        if since_utc is not None or until_utc is not None:
            if opened_utc is None:
                within_window = False
            else:
                after_ok = (since_utc is None) or (opened_utc >= since_utc)
                before_ok = (until_utc is None) or (opened_utc <= until_utc)
                within_window = after_ok and before_ok
        else:
            within_window = opened_utc is not None

        candidates.append(
            OTRSCandidate(
                ticket_id=bucket["ticket_id"],
                ticket_number=tn,
                title=bucket["title"],
                queue_name=bucket["queue_name"],
                state_name=bucket["state_name"],
                opened_at_utc=opened_utc,
                created_at=opened_utc.isoformat() if opened_utc else "",
                created_at_sp=format_datetime_sp(opened_utc),
                exact_rec_match=True,
                operation_id_match=op_match,
                bl_match=bl_match,
                bl_conflict=bl_conflict,
                title_match=title_match,
                article_match=article_match,
                sender_match=sender_match,
                within_time_window=within_window,
            )
        )

    if not candidates:
        return "none", None, [], "Nenhum ticket OTRS encontrado com correspondência exata da REC."

    # 1. Highest-confidence unique correlation: exact operation_id inside window without BL conflict
    op_matches = [c for c in candidates if c.operation_id_match and c.within_time_window and not c.bl_conflict]
    if len(op_matches) == 1:
        return (
            "unequivocal",
            op_matches[0],
            candidates,
            f"Ticket OTRS {op_matches[0].ticket_number} confirmado por identificador único da operação, REC e janela temporal.",
        )
    if len(op_matches) > 1:
        return (
            "ambiguous",
            None,
            candidates,
            f"Foram encontrados {len(op_matches)} tickets OTRS com o mesmo identificador único da operação; intervenção humana obrigatória.",
        )

    # 2. Evaluate all candidates inside the temporal window without BL conflict
    in_window = [c for c in candidates if c.within_time_window]
    if not in_window:
        return (
            "divergent_or_unconfirmed",
            None,
            candidates,
            (
                f"Foram encontrados {len(candidates)} ticket(s) mencionando a REC {rec_id}, porém fora da janela temporal "
                "esperada ou sem data de abertura válida; intervenção humana obrigatória."
            ),
        )

    non_conflicting = [c for c in in_window if not c.bl_conflict]
    if not non_conflicting:
        return (
            "divergent_or_unconfirmed",
            None,
            candidates,
            (
                f"Divergência de designação operadora detectada nos {len(in_window)} ticket(s) OTRS candidatos "
                f"para a REC {rec_id}; vínculo automático bloqueado."
            ),
        )

    if len(non_conflicting) > 1:
        return (
            "ambiguous",
            None,
            candidates,
            (
                f"Foram encontrados {len(non_conflicting)} tickets OTRS concorrentes na janela temporal para a REC {rec_id}; "
                "reconciliação humana obrigatória (nenhum selecionado automaticamente)."
            ),
        )

    sole = non_conflicting[0]
    if sole.is_unequivocal:
        return (
            "unequivocal",
            sole,
            candidates,
            (
                f"Ticket OTRS {sole.ticket_number} confirmado de forma inequívoca por REC exata, "
                f"designação operadora ({bl_norm}) e abertura em {sole.created_at_sp} (Brasília)."
            ),
        )

    return (
        "divergent_or_unconfirmed",
        None,
        candidates,
        (
            f"Ticket OTRS {sole.ticket_number} menciona a REC {rec_id}, mas não confirmou designação operadora "
            "nem identificador único da operação; encaminhado para confirmação humana."
        ),
    )


def evaluate_otrs_candidates(
    rows: list[dict[str, Any]],
    *,
    rec_id: str,
    bl_dados: str = "",
    operation_id: str = "",
    sender_hint: str = "",
    since: datetime | None = None,
    until: datetime | None = None,
) -> list[OTRSCandidate]:
    """Compatibility helper returning [chosen] if unequivocal, else all matching candidates."""
    decision, chosen, all_candidates, _reason = classify_otrs_candidates(
        rows,
        rec_id=rec_id,
        bl_dados=bl_dados,
        operation_id=operation_id,
        sender_hint=sender_hint,
        since=since,
        until=until,
    )
    if decision == "unequivocal" and chosen is not None:
        return [chosen]
    return all_candidates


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
    """Locate the OTRS Ticket# for one REC using strict temporal & unequivocal correlation.

    - Post-send (email_sent_at present): searches from email_sent_at - clock_skew up to
      email_sent_at + window_minutes (default 30 min). Never auto-resends on expiration.
    - Pre-send manual verification (email_sent_at absent): uses a window compatible with
      portal_opened_at.
    - Never selects the first or most recent candidate blindly; ambiguous, divergent, or
      unconfirmed matches always route to NEEDS_INTERVENTION.
    """
    current_utc = normalize_datetime_utc(now or timezone.now())
    assert current_utc is not None
    window_mins = max(5, min(int(window_minutes or DEFAULT_OTRS_WINDOW_MINUTES), 240))

    is_post_send = record.email_sent_at is not None
    if is_post_send:
        since_utc, until_utc, deadline_utc = compute_post_send_window(
            record,
            window_minutes=window_mins,
            now=current_utc,
        )
        correlation_mode = "post_send"
    else:
        since_utc, until_utc = compute_pre_send_window(record, now=current_utc)
        deadline_utc = None
        correlation_mode = "pre_send"

    # External read-only query happens OUTSIDE any DB write transaction!
    if otrs_client is not None:
        raw_rows = otrs_client.find_pbroker_tickets(
            rec_id=record.rec_id,
            since=since_utc,
            until=until_utc,
            limit=25,
        )
    elif simulation_mode:
        raw_rows = _query_local_mirror(record, since=since_utc, until=until_utc)
    else:
        otrs_integration = Integration.objects.filter(key=Integration.Key.OTRS).first()
        notice = otrs_configuration_notice(otrs_integration)
        if notice:
            return {"status": "otrs_not_configured", "message": notice}
        client = configured_otrs_client(otrs_integration)
        raw_rows = client.find_pbroker_tickets(
            rec_id=record.rec_id,
            since=since_utc,
            until=until_utc,
            limit=25,
        )

    decision, chosen, candidates, diagnostic_reason = classify_otrs_candidates(
        raw_rows,
        rec_id=record.rec_id,
        bl_dados=record.operator_designation,
        operation_id=str(record.email_operation_key or "").strip(),
        sender_hint=sender_hint,
        since=since_utc,
        until=until_utc,
    )

    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
        previous = locked.state
        meta = dict(locked.claro_payload_meta or {}) if isinstance(locked.claro_payload_meta, dict) else {}

        if decision == "unequivocal" and chosen is not None:
            locked.otrs_ticket_number = chosen.ticket_number
            locked.otrs_ticket_external_id = chosen.ticket_id
            locked.otrs_queue_name = chosen.queue_name[:200]
            locked.otrs_ticket_opened_at = chosen.opened_at_utc
            locked.otrs_candidates = [chosen.to_safe_dict()]
            locked.otrs_located_at = current_utc
            locked.state = ClaroPBrokerState.AWAITING_CLARO_REGISTRATION
            locked.failed_stage = ClaroPBrokerRecord.FailedStage.NONE
            locked.last_error = ""
            locked.last_error_code = ""
            locked.next_attempt_at = None
            clock_delta_seconds = (
                round((chosen.opened_at_utc - current_utc).total_seconds(), 1)
                if chosen.opened_at_utc is not None
                else None
            )
            meta["otrs_correlation"] = {
                "status": "unequivocal",
                "mode": correlation_mode,
                "verified_at_utc": current_utc.isoformat(),
                "window_since_utc": since_utc.isoformat(),
                "window_until_utc": until_utc.isoformat(),
                "ticket_opened_at_utc": chosen.created_at,
                "ticket_opened_at_sp": chosen.created_at_sp,
                "clock_delta_seconds": clock_delta_seconds,
                "operation_id_match": chosen.operation_id_match,
                "bl_match": chosen.bl_match,
                "title_match": chosen.title_match,
                "article_match": chosen.article_match,
            }
            locked.claro_payload_meta = meta
            locked.save(update_fields=(
                "otrs_ticket_number",
                "otrs_ticket_external_id",
                "otrs_queue_name",
                "otrs_ticket_opened_at",
                "otrs_candidates",
                "otrs_located_at",
                "state",
                "failed_stage",
                "last_error",
                "last_error_code",
                "next_attempt_at",
                "claro_payload_meta",
                "updated_at",
            ))
            record_pbroker_event(
                record=locked,
                action="OTRS_TICKET_LOCATED",
                previous_state=previous,
                new_state=locked.state,
                actor=actor,
                justification=diagnostic_reason,
                metadata={
                    "ticket_number": chosen.ticket_number,
                    "ticket_id": chosen.ticket_id,
                    "queue_name": chosen.queue_name,
                    "ticket_opened_at_utc": chosen.created_at,
                    "ticket_opened_at_sp": chosen.created_at_sp,
                    "operation_id_match": chosen.operation_id_match,
                    "bl_match": chosen.bl_match,
                    "sender_match": chosen.sender_match,
                    "correlation_mode": correlation_mode,
                },
                run=run,
                audit_description=f"Ticket OTRS {chosen.ticket_number} correlacionado de forma inequívoca à REC {locked.rec_id}",
            )
            return {
                "status": "located",
                "ticket_number": chosen.ticket_number,
                "ticket_opened_at": chosen.opened_at_utc,
                "record": locked,
            }

        if decision in {"ambiguous", "divergent_or_unconfirmed"}:
            locked.otrs_candidates = [c.to_safe_dict() for c in candidates[:10]]
            meta["otrs_correlation"] = {
                "status": decision,
                "mode": correlation_mode,
                "checked_at_utc": current_utc.isoformat(),
                "window_since_utc": since_utc.isoformat(),
                "window_until_utc": until_utc.isoformat(),
                "candidate_count": len(candidates),
            }
            locked.claro_payload_meta = meta
            locked.save(update_fields=("otrs_candidates", "claro_payload_meta", "updated_at"))
            error_code = "otrs_multiple_candidates" if decision == "ambiguous" else "otrs_unconfirmed_match"
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.OTRS,
                error_message=diagnostic_reason,
                error_code=error_code,
                force_intervention=True,
                actor=actor,
                run=run,
                metadata={
                    "decision": decision,
                    "correlation_mode": correlation_mode,
                    "candidate_numbers": [c.ticket_number for c in candidates[:10]],
                },
            )
            return {
                "status": "ambiguous" if decision == "ambiguous" else "unconfirmed",
                "candidates": locked.otrs_candidates,
                "message": diagnostic_reason,
                "record": locked,
            }

        # Zero candidates found
        if is_post_send and deadline_utc is not None and current_utc > deadline_utc:
            meta["otrs_correlation"] = {
                "status": "window_expired",
                "mode": correlation_mode,
                "checked_at_utc": current_utc.isoformat(),
                "window_since_utc": since_utc.isoformat(),
                "deadline_utc": deadline_utc.isoformat(),
                "auto_resend_blocked": True,
            }
            locked.claro_payload_meta = meta
            locked.save(update_fields=("claro_payload_meta", "updated_at"))
            mark_recoverable_or_intervention(
                record=locked,
                stage=ClaroPBrokerRecord.FailedStage.OTRS,
                error_message=(
                    f"Janela de busca OTRS ({window_mins} min a partir do envio) expirada sem localizar chamado; "
                    "reenvio automático bloqueado (intervenção humana necessária)."
                ),
                error_code="otrs_window_expired",
                force_intervention=True,
                actor=actor,
                run=run,
                metadata={
                    "window_minutes": window_mins,
                    "window_since_utc": since_utc.isoformat(),
                    "deadline_utc": deadline_utc.isoformat(),
                },
            )
            return {"status": "expired", "record": locked}

        if locked.state == ClaroPBrokerState.EMAIL_SENT:
            locked.state = ClaroPBrokerState.AWAITING_OTRS_TICKET
            locked.save(update_fields=("state", "updated_at"))
        return {"status": "waiting", "record": locked}
