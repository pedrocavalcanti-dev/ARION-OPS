"""Scoped historical backlog ledger, stock continuity, and peak metrics.

Built strictly from locally persisted OTRS lifecycle intervals (OTRSBacklogInterval)
and OTRS transition events (OTRSTicketEvent). Never reconstructs past stock from
today's ticket status and never takes write locks on read-only analytical queries.
"""
from collections import defaultdict
from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db.models import Count, Max, Min, Q
from django.utils import timezone

from aplicativos.configuracoes.data_scope import DataScopeService
from aplicativos.integracoes.models import (
    OTRSBacklogCheckpoint,
    OTRSBacklogHistory,
    OTRSTicket,
    OTRSTicketEvent,
)
from aplicativos.integracoes.otrs_queues import NOC_HISTORY_SCOPE, NOC_QUEUE_NAMES
from aplicativos.integracoes.services.otrs_status import BACKLOG_STATUSES, business_status_query

INTAKE_QUEUES = frozenset({"ATENDIMENTO", "NOC - SERVICE DESK"})
DIMENSION_FILTER_KEYS = frozenset({
    "provider", "uf", "city", "client", "project", "circuit", "ticket_number",
    "service", "sla", "priority", "termination_reason", "responsible",
})


def _scoped_intervals(coverage, *, user, links, filters, apply_filters):
    intervals = coverage.intervals.all()
    is_global = user is None or DataScopeService.is_global(user)
    # Dimension filters without a historical ledger use current permitted associations,
    # never the ticket's current operational state, queue, or classification.
    dimension_filters = {
        k: v for k, v in (filters or {}).items()
        if v and k in DIMENSION_FILTER_KEYS
    }
    if dimension_filters or not is_global:
        tickets = OTRSTicket.objects.all()
        if not is_global:
            tickets = tickets.filter(
                config_items__is_present_in_source=True,
                config_items__cmdb_link__in=links,
            )
        tickets = apply_filters(tickets, links, dimension_filters)
        intervals = intervals.filter(ticket_external_id__in=tickets.values("external_id"))
    active = Q(known=True, business_status__in=BACKLOG_STATUSES) & ~Q(responsibility="IMPROCEDENTE")
    if (filters or {}).get("queue"):
        # Queue membership belongs to the historical interval, never today's mirror.
        intervals = intervals.filter(Q(known=False) | Q(queue_name=filters["queue"]))
    if (filters or {}).get("status"):
        active &= business_status_query("business_status", filters["status"])
    if (filters or {}).get("source_state"):
        state = filters["source_state"]
        active &= (
            business_status_query("business_status", state)
            if state in {"OPEN", "PENDING", "RESOLVED", "CLOSED", "CANCELED", "SCHEDULED", "UNKNOWN"}
            else Q(external_state_name=state)
        )
    if (filters or {}).get("responsibility"):
        active &= Q(responsibility=filters["responsibility"])
    return intervals, active


def _is_impossible_backlog_filter(filters):
    filters = filters or {}
    if filters.get("queue") not in (None, "", *NOC_QUEUE_NAMES):
        return True
    if filters.get("origin") not in (None, "", "SUPPORT"):
        return True
    if filters.get("stage"):
        return True
    if filters.get("responsibility") == "IMPROCEDENTE":
        return True
    if filters.get("status") in {"RESOLVED", "CLOSED", "CANCELED", "SCHEDULED", "UNKNOWN"}:
        return True
    return False


def _merge_ticket_spans(rows, *, age_over_24h=False):
    """Merge overlapping or adjacent eligible intervals per ticket into disjoint spans.

    Moving between NOC - ATACADO and NOC - TRIAGEM (or OPEN <-> PENDING) produces
    adjacent intervals [t0, t1) and [t1, t2) which collapse into a single continuous
    membership span [t0, t2) with zero artificial entry or exit.
    """
    raw_by_ticket = defaultdict(list)
    created_by_ticket = {}
    for tid, st, en, created, qname in rows:
        eff_start = st
        if age_over_24h and created:
            eff_start = max(eff_start, created + timedelta(hours=24))
        if eff_start < en:
            raw_by_ticket[tid].append((eff_start, en, qname or ""))
        if created and tid not in created_by_ticket:
            created_by_ticket[tid] = created

    merged = {}
    for tid, spans in raw_by_ticket.items():
        spans.sort(key=lambda item: (item[0], item[1]))
        out = []
        cur_s, cur_e, first_q = spans[0]
        last_q = first_q
        for s, e, qname in spans[1:]:
            if s <= cur_e:
                if e > cur_e:
                    cur_e = e
                    last_q = qname
            else:
                out.append((cur_s, cur_e, first_q, last_q))
                cur_s, cur_e, first_q, last_q = s, e, qname, qname
        out.append((cur_s, cur_e, first_q, last_q))
        merged[tid] = out
    return merged, created_by_ticket


def _compute_peak_from_merged(merged, b_start, b_through):
    """Compute exact simultaneous peak inside [b_start, b_through) using already-merged spans."""
    if (b_through - b_start) <= timedelta(hours=1):
        return None, None
    events = []
    for spans in merged.values():
        for s, e, _fq, _lq in spans:
            eff_s = max(s, b_start)
            eff_e = min(e, b_through)
            if eff_s < eff_e:
                events.append((eff_s, 1))
                events.append((eff_e, -1))
    if not events:
        return None, None
    events.sort(key=lambda item: (item[0], item[1]))
    current = 0
    best_val = 0
    best_at = None
    i = 0
    n = len(events)
    while i < n:
        ts = events[i][0]
        while i < n and events[i][0] == ts:
            current += events[i][1]
            i += 1
        if current > best_val:
            best_val = current
            best_at = ts
    return (best_val, best_at) if best_at is not None else (None, None)


def _classify_entry(tid, idx, s, w_start, *, created_at, prev_exit_at, ev_list, eligible_queues, single_queue):
    """Classify a backlog membership entry into new | reopened | transfer_in."""
    if idx > 0:
        # Ticket previously belonged to this backlog scope, left, and returned at s.
        if prev_exit_at is not None and ev_list:
            exit_evs = [ev for ev in ev_list if abs((ev[0] - prev_exit_at).total_seconds()) <= 2]
            enter_evs = [ev for ev in ev_list if abs((ev[0] - s).total_seconds()) <= 2]
            exited_by_terminal_or_state = any(
                ev[2] in {"RESOLVED", "CLOSED", "CANCELED", "SCHEDULED", "UNKNOWN"} or ev[1] == "Merged"
                for ev in exit_evs
            )
            exited_by_move = any(
                ev[1] == "Move" and ev[3] not in eligible_queues
                for ev in exit_evs
            )
            entered_by_move = any(
                ev[1] == "Move" and ev[3] in eligible_queues
                for ev in enter_evs
            )
            if exited_by_move and not exited_by_terminal_or_state and entered_by_move:
                return "transfer_in"
        return "reopened"

    # First backlog span for this ticket in this scope.
    if ev_list:
        prior_evs = [ev for ev in ev_list if ev[0] < s - timedelta(seconds=1)]
        at_evs = [ev for ev in ev_list if abs((ev[0] - s).total_seconds()) <= 2]
        if any(ev[2] in {"RESOLVED", "CLOSED", "CANCELED"} for ev in prior_evs):
            return "reopened"
        if single_queue and any(ev[3] in NOC_QUEUE_NAMES and ev[3] not in eligible_queues for ev in prior_evs):
            return "transfer_in"
        if any(ev[1] == "Move" and ev[3] in eligible_queues for ev in at_evs):
            prior_queues = {ev[3] for ev in prior_evs if ev[3]}
            non_intake_prior = prior_queues - INTAKE_QUEUES - eligible_queues
            if non_intake_prior:
                return "transfer_in"
            if created_at and created_at < w_start:
                return "transfer_in"
            if created_at and (s - created_at) > timedelta(minutes=15):
                return "transfer_in"
    elif created_at and created_at < w_start:
        return "transfer_in"
    return "new"


def _classify_exit(tid, e, *, is_last_span, ev_list, ticket_info, eligible_queues):
    """Classify a backlog membership exit into resolved | canceled | transfer_out | scheduled | other.

    Prioritizes terminal status transitions over simultaneous queue moves so a
    combined StateUpdate + Move never double-counts.
    """
    if ev_list:
        at_evs = [ev for ev in ev_list if abs((ev[0] - e).total_seconds()) <= 2]
        if any(ev[2] in {"RESOLVED", "CLOSED"} or ev[1] == "Merged" for ev in at_evs):
            return "resolved"
        if any(ev[2] == "CANCELED" for ev in at_evs):
            return "canceled"
        if any(ev[1] == "Move" and ev[3] not in eligible_queues for ev in at_evs):
            return "transfer_out"
        if any(ev[2] == "SCHEDULED" for ev in at_evs):
            return "scheduled"
        if any(ev[2] == "UNKNOWN" for ev in at_evs):
            return "other"

    if is_last_span and ticket_info is not None:
        status, queue_name, resp = ticket_info
        if status in {"RESOLVED", "CLOSED"}:
            return "resolved"
        if status == "CANCELED":
            return "canceled"
        if resp == "IMPROCEDENTE":
            return "other"
        if status == "SCHEDULED":
            return "scheduled"
        if queue_name and queue_name not in eligible_queues:
            return "transfer_out"
    return "other"


def _unknown_at(unknown_spans, instant):
    """Count distinct tickets with an unknown interval covering instant (s < instant <= e)."""
    return len({tid for tid, s, e in unknown_spans if s < instant <= e})


def _checkpoint_coverage_summary():
    agg = OTRSBacklogCheckpoint.objects.aggregate(
        total=Count("id"),
        earliest=Min("slot_at"),
        latest=Max("slot_at"),
    )
    earliest = agg.get("earliest")
    latest = agg.get("latest")
    return {
        "count": agg.get("total") or 0,
        "earliest_at": timezone.localtime(earliest).isoformat() if earliest else None,
        "latest_at": timezone.localtime(latest).isoformat() if latest else None,
        "earliest_label": timezone.localtime(earliest).strftime("%d/%m/%Y %H:%M") if earliest else None,
        "latest_label": timezone.localtime(latest).strftime("%d/%m/%Y %H:%M") if latest else None,
    }


def _evaluate_window(
    merged,
    created_by_ticket,
    unknown_spans,
    ev_by_tid,
    ticket_info_map,
    *,
    w_start,
    w_end,
    coverage_earliest,
    effective_through,
    requested_end,
    eligible_queues,
    single_queue,
    collect_ticket_ids=False,
    preclassified_exits=None,
):
    """Evaluate exact backlog stock & transition ledger on half-open [w_start, w_end)."""
    is_partial = requested_end > effective_through
    effective_end = min(w_end, effective_through)
    if effective_end <= w_start or effective_end <= coverage_earliest:
        return {
            "covered": False,
            "start_covered": False,
            "end_covered": False,
            "is_partial": is_partial,
            "backlog_initial": None,
            "entries_new": 0,
            "entries_reopened": 0,
            "entries_transfer_in": 0,
            "entries_total": 0,
            "exits_resolved": 0,
            "exits_canceled": 0,
            "exits_transfer_out": 0,
            "exits_scheduled": 0,
            "exits_other": 0,
            "exits_total": 0,
            "backlog_final": None,
            "backlog_delta": None,
            "unknown_start": 0,
            "unknown_end": 0,
            "reconciled": False,
            "start_at": w_start.isoformat(),
            "end_at": effective_end.isoformat(),
            **({"ticket_ids": {}} if collect_ticket_ids else {}),
        }

    unknown_start = _unknown_at(unknown_spans, w_start)
    unknown_end = _unknown_at(unknown_spans, effective_end)
    start_covered = (w_start >= coverage_earliest) and (w_start <= effective_through) and (unknown_start == 0)
    end_covered = (effective_end > coverage_earliest) and (effective_end <= effective_through) and (unknown_end == 0)

    initial_count = 0
    final_count = 0
    entries_new = entries_reopened = entries_transfer_in = 0
    exits_resolved = exits_canceled = exits_transfer_out = exits_scheduled = exits_other = 0
    bucket_tids = defaultdict(set) if collect_ticket_ids else None

    for tid, spans in merged.items():
        ev_list = ev_by_tid.get(tid)
        t_info = ticket_info_map.get(tid)
        cr = created_by_ticket.get(tid)
        last_idx = len(spans) - 1
        for idx, (s, e, _fq, _lq) in enumerate(spans):
            if s < w_start <= e:
                initial_count += 1
                if collect_ticket_ids:
                    bucket_tids["initial"].add(tid)
            if s < effective_end <= e:
                final_count += 1
                if collect_ticket_ids:
                    bucket_tids["final"].add(tid)
            if w_start <= s < effective_end:
                prev_e = spans[idx - 1][1] if idx > 0 else None
                kind = _classify_entry(
                    tid, idx, s, w_start,
                    created_at=cr, prev_exit_at=prev_e, ev_list=ev_list,
                    eligible_queues=eligible_queues, single_queue=single_queue,
                )
                if kind == "new":
                    entries_new += 1
                elif kind == "reopened":
                    entries_reopened += 1
                else:
                    entries_transfer_in += 1
                if collect_ticket_ids:
                    bucket_tids[f"entry_{kind}"].add(tid)
            if w_start <= e < effective_end:
                if preclassified_exits is not None and (tid, idx) in preclassified_exits:
                    kind = preclassified_exits[(tid, idx)]
                else:
                    kind = _classify_exit(
                        tid, e, is_last_span=(idx == last_idx),
                        ev_list=ev_list, ticket_info=t_info, eligible_queues=eligible_queues,
                    )
                if kind == "resolved":
                    exits_resolved += 1
                elif kind == "canceled":
                    exits_canceled += 1
                elif kind == "transfer_out":
                    exits_transfer_out += 1
                elif kind == "scheduled":
                    exits_scheduled += 1
                    exits_other += 1
                else:
                    exits_other += 1
                if collect_ticket_ids:
                    bucket_tids[f"exit_{kind}"].add(tid)

    entries_total = entries_new + entries_reopened + entries_transfer_in
    exits_total = exits_resolved + exits_canceled + exits_transfer_out + exits_other
    backlog_initial = initial_count if start_covered else None
    backlog_final = final_count if end_covered else None
    backlog_delta = (backlog_final - backlog_initial) if (backlog_initial is not None and backlog_final is not None) else None
    reconciled = (
        backlog_initial is not None
        and backlog_final is not None
        and (backlog_initial + entries_total - exits_total == backlog_final)
    )
    payload = {
        "covered": start_covered and end_covered,
        "start_covered": start_covered,
        "end_covered": end_covered,
        "is_partial": is_partial,
        "backlog_initial": backlog_initial,
        "entries_new": entries_new,
        "entries_reopened": entries_reopened,
        "entries_transfer_in": entries_transfer_in,
        "entries_total": entries_total,
        "exits_resolved": exits_resolved,
        "exits_canceled": exits_canceled,
        "exits_transfer_out": exits_transfer_out,
        "exits_scheduled": exits_scheduled,
        "exits_other": exits_other,
        "exits_total": exits_total,
        "backlog_final": backlog_final,
        "backlog_delta": backlog_delta,
        "unknown_start": unknown_start,
        "unknown_end": unknown_end,
        "reconciled": reconciled,
        "start_at": timezone.localtime(w_start).isoformat(),
        "end_at": timezone.localtime(effective_end - timedelta(microseconds=1)).isoformat(),
        "start_label": timezone.localtime(w_start).strftime("%d/%m/%Y %H:%M"),
        "end_label": timezone.localtime(effective_end - timedelta(microseconds=1)).strftime("%d/%m/%Y %H:%M"),
    }
    if collect_ticket_ids:
        payload["ticket_ids"] = {k: sorted(v) for k, v in bucket_tids.items()}
    return payload


def reconstructed_backlog(*, user, links, filters, buckets, period_end, apply_filters, period_start=None, now=None):
    """Compute scoped reconstructed backlog series + exact period transition ledger."""
    coverage = OTRSBacklogHistory.objects.filter(queue_name=NOC_HISTORY_SCOPE).first()
    checkpoints = _checkpoint_coverage_summary()
    if coverage is None:
        return {
            "loaded": False, "available": False, "points": {}, "kind": "reconstructed",
            "period_ledger": None, "checkpoints": checkpoints,
            "message": "Histórico de eventos OTRS ainda não sincronizado; capturas FULL são observações separadas.",
        }

    filters = filters or {}
    now_dt = now or timezone.now()
    effective_through = min(coverage.through, now_dt)
    impossible = _is_impossible_backlog_filter(filters)
    single_queue = bool(filters.get("queue"))
    eligible_queues = {filters["queue"]} if single_queue else set(NOC_QUEUE_NAMES)

    if period_start is None and buckets:
        period_start = min(b[2] for b in buckets)
    elif period_start is None:
        period_start = effective_through

    window_min = min([period_start, *(b[2] for b in buckets)]) if buckets else period_start
    window_max = min(max([period_end, *(b[3] for b in buckets)]) if buckets else period_end, effective_through)

    merged = {}
    created_by_ticket = {}
    unknown_spans = []
    ev_by_tid = defaultdict(list)
    ticket_info_map = {}

    if not impossible and window_max > coverage.earliest_at and window_max > window_min:
        intervals, active = _scoped_intervals(
            coverage, user=user, links=links, filters=filters, apply_filters=apply_filters,
        )
        age_over_24h = filters.get("age_bucket") == "OVER_24H"
        touched_ids = set(
            intervals.filter(active, started_at__lt=window_max, ended_at__gte=window_min)
            .values_list("ticket_external_id", flat=True)
            .distinct()
        )
        if touched_ids:
            raw_rows = list(
                intervals.filter(active, ticket_external_id__in=touched_ids, started_at__lt=window_max)
                .values_list("ticket_external_id", "started_at", "ended_at", "source_created_at", "queue_name")
            )
            merged, created_by_ticket = _merge_ticket_spans(raw_rows, age_over_24h=age_over_24h)
        unknown_spans = list(
            intervals.filter(known=False, started_at__lt=window_max, ended_at__gte=window_min)
            .values_list("ticket_external_id", "started_at", "ended_at")
        )

        # Load transition events ONLY for tickets that actually entered or exited during [window_min, window_max).
        transition_tids = set()
        for tid, spans in merged.items():
            for s, e, _fq, _lq in spans:
                if (window_min <= s < window_max) or (window_min <= e < window_max):
                    transition_tids.add(tid)
                    break
        if transition_tids:
            for tid_val, occ, etype, bstatus, qname in (
                OTRSTicketEvent.objects.filter(ticket__external_id__in=transition_tids)
                .order_by("occurred_at", "external_id")
                .values_list("ticket__external_id", "occurred_at", "event_type", "business_status", "queue_name")
            ):
                ev_by_tid[tid_val].append((occ, etype, bstatus, qname or ""))
            for ext_id, bstatus, qname, resp in (
                OTRSTicket.objects.filter(external_id__in=transition_tids)
                .values_list("external_id", "business_status", "queue_name", "responsibility_normalized")
            ):
                ticket_info_map[ext_id] = (bstatus, qname or "", resp or "")

    # Pre-index events by (tid, second_bucket) for O(1) lookup at exit/entry timestamps.
    ev_by_tid_sec = defaultdict(list)
    for tid_val, evs in ev_by_tid.items():
        for ev in evs:
            ev_by_tid_sec[(tid_val, int(ev[0].timestamp()))].append(ev)

    def _events_near(tid_val, ts):
        sec = int(ts.timestamp())
        out = []
        for delta in (-2, -1, 0, 1, 2):
            bucket = ev_by_tid_sec.get((tid_val, sec + delta))
            if bucket:
                out.extend(bucket)
        return out

    # Pre-classify exits once across all spans so evaluating 12-36 buckets is O(1) per span.
    preclassified_exits = {}
    for tid_val, spans in merged.items():
        t_info = ticket_info_map.get(tid_val)
        last_idx = len(spans) - 1
        for idx, (_s, e, _fq, _lq) in enumerate(spans):
            if window_min <= e < window_max:
                at_evs = _events_near(tid_val, e)
                preclassified_exits[(tid_val, idx)] = _classify_exit(
                    tid_val, e, is_last_span=(idx == last_idx),
                    ev_list=at_evs, ticket_info=t_info, eligible_queues=eligible_queues,
                )

    period_ledger = _evaluate_window(
        merged, created_by_ticket, unknown_spans, ev_by_tid, ticket_info_map,
        w_start=period_start, w_end=period_end,
        coverage_earliest=coverage.earliest_at, effective_through=effective_through,
        requested_end=period_end, eligible_queues=eligible_queues, single_queue=single_queue,
        preclassified_exits=preclassified_exits,
    )

    points = {}
    for key, _label, b_start, b_end in buckets:
        through = min(b_end, period_end, effective_through)
        if b_start >= through or through <= coverage.earliest_at:
            continue
        pos = (through - b_start).total_seconds() / max(1.0, (b_end - b_start).total_seconds())
        b_ledger = _evaluate_window(
            merged, created_by_ticket, unknown_spans, ev_by_tid, ticket_info_map,
            w_start=b_start, w_end=min(b_end, period_end),
            coverage_earliest=coverage.earliest_at, effective_through=effective_through,
            requested_end=min(b_end, period_end), eligible_queues=eligible_queues, single_queue=single_queue,
            preclassified_exits=preclassified_exits,
        )
        value = b_ledger["backlog_final"]
        unknown = b_ledger["unknown_end"]
        peak_val, peak_at = (None, None) if (impossible or value is None) else _compute_peak_from_merged(merged, b_start, through)
        if value is not None and peak_val is not None and peak_val < value:
            peak_val, peak_at = value, through - timedelta(microseconds=1)
        points[key] = {
            "value": value,
            "unknown_tickets": unknown,
            "at": (through - timedelta(microseconds=1)).isoformat(),
            "position": pos,
            "peak_value": peak_val,
            "peak_at": peak_at.isoformat() if peak_at else None,
            "backlog_initial": b_ledger["backlog_initial"],
            "entries_new": b_ledger["entries_new"],
            "entries_reopened": b_ledger["entries_reopened"],
            "entries_transfer_in": b_ledger["entries_transfer_in"],
            "entries_total": b_ledger["entries_total"],
            "exits_resolved": b_ledger["exits_resolved"],
            "exits_canceled": b_ledger["exits_canceled"],
            "exits_transfer_out": b_ledger["exits_transfer_out"],
            "exits_scheduled": b_ledger["exits_scheduled"],
            "exits_other": b_ledger["exits_other"],
            "exits_total": b_ledger["exits_total"],
            "backlog_final": value,
            "backlog_delta": b_ledger["backlog_delta"],
            "is_partial": b_ledger["is_partial"],
            "covered": b_ledger["covered"],
        }

    known_points = [p for p in points.values() if p["value"] is not None]
    missing = len(buckets) - len(known_points)
    earliest_local = timezone.localtime(coverage.earliest_at).strftime("%d/%m/%Y %H:%M")
    through_local = timezone.localtime(coverage.through).strftime("%d/%m/%Y %H:%M")
    message = f"Histórico indisponível em {missing} período(s)." if missing else ""
    coverage_note = (
        f"Histórico indisponível em {missing} período(s). Cobertura de eventos OTRS: {earliest_local} até {through_local}."
        if missing else
        f"Reconstruído por eventos OTRS (cobertura de {earliest_local} até {through_local})."
    )
    return {
        "loaded": True,
        "available": bool(known_points) or bool(period_ledger and period_ledger["end_covered"]),
        "kind": "reconstructed",
        "points": points,
        "point_count": len(known_points),
        "missing_intervals": missing,
        "has_gaps": missing > 0 or bool(period_ledger and (period_ledger["unknown_start"] or period_ledger["unknown_end"])),
        "is_partial": bool(period_ledger and period_ledger["is_partial"]),
        "earliest_at": coverage.earliest_at.isoformat(),
        "earliest_label": earliest_local,
        "through": coverage.through.isoformat(),
        "through_label": through_local,
        "message": message,
        "coverage_note": coverage_note,
        "source": "OTRS ticket_history: estados, filas e procedência",
        "period_ledger": period_ledger,
        "checkpoints": checkpoints,
    }


def reconstructed_day_detail(*, user, links, filters, target_date, apply_filters, now=None):
    """Return complete daily backlog ledger + participating ticket external IDs for a local date."""
    zone = ZoneInfo(settings.TIME_ZONE)
    w_start = datetime.combine(target_date, time.min, tzinfo=zone).astimezone(dt_timezone.utc)
    w_end = datetime.combine(target_date + timedelta(days=1), time.min, tzinfo=zone).astimezone(dt_timezone.utc)
    now_dt = now or timezone.now()
    today_local = timezone.localtime(now_dt).date()

    coverage = OTRSBacklogHistory.objects.filter(queue_name=NOC_HISTORY_SCOPE).first()
    if coverage is None:
        return {
            "date": target_date.isoformat(),
            "status": "future" if target_date > today_local else "no_coverage",
            "covered": False,
            "is_partial": target_date == today_local,
            "ledger": None,
            "ticket_ids": {},
            "message": "Histórico de eventos OTRS ainda não sincronizado.",
        }

    effective_through = min(coverage.through, now_dt)
    if target_date > today_local:
        return {
            "date": target_date.isoformat(),
            "status": "future",
            "covered": False,
            "is_partial": False,
            "ledger": None,
            "ticket_ids": {},
            "message": "Dia futuro: ainda sem dados operacionais.",
        }

    filters = filters or {}
    impossible = _is_impossible_backlog_filter(filters)
    single_queue = bool(filters.get("queue"))
    eligible_queues = {filters["queue"]} if single_queue else set(NOC_QUEUE_NAMES)

    merged = {}
    created_by_ticket = {}
    unknown_spans = []
    ev_by_tid = defaultdict(list)
    ticket_info_map = {}

    effective_end = min(w_end, effective_through)
    if not impossible and effective_end > coverage.earliest_at and effective_end > w_start:
        intervals, active = _scoped_intervals(
            coverage, user=user, links=links, filters=filters, apply_filters=apply_filters,
        )
        touched_ids = set(
            intervals.filter(active, started_at__lt=effective_end, ended_at__gte=w_start)
            .values_list("ticket_external_id", flat=True)
            .distinct()
        )
        if touched_ids:
            raw_rows = list(
                intervals.filter(active, ticket_external_id__in=touched_ids, started_at__lt=effective_end)
                .values_list("ticket_external_id", "started_at", "ended_at", "source_created_at", "queue_name")
            )
            merged, created_by_ticket = _merge_ticket_spans(raw_rows, age_over_24h=(filters.get("age_bucket") == "OVER_24H"))
            for tid_val, occ, etype, bstatus, qname in (
                OTRSTicketEvent.objects.filter(ticket__external_id__in=touched_ids)
                .order_by("occurred_at", "external_id")
                .values_list("ticket__external_id", "occurred_at", "event_type", "business_status", "queue_name")
            ):
                ev_by_tid[tid_val].append((occ, etype, bstatus, qname or ""))
            for ext_id, bstatus, qname, resp in (
                OTRSTicket.objects.filter(external_id__in=touched_ids)
                .values_list("external_id", "business_status", "queue_name", "responsibility_normalized")
            ):
                ticket_info_map[ext_id] = (bstatus, qname or "", resp or "")
        unknown_spans = list(
            intervals.filter(known=False, started_at__lt=effective_end, ended_at__gte=w_start)
            .values_list("ticket_external_id", "started_at", "ended_at")
        )

    ledger = _evaluate_window(
        merged, created_by_ticket, unknown_spans, ev_by_tid, ticket_info_map,
        w_start=w_start, w_end=w_end,
        coverage_earliest=coverage.earliest_at, effective_through=effective_through,
        requested_end=w_end, eligible_queues=eligible_queues, single_queue=single_queue,
        collect_ticket_ids=True,
    )
    ticket_ids = ledger.pop("ticket_ids", {})
    status = "today" if target_date == today_local else ("normal" if ledger["end_covered"] else "no_coverage")
    return {
        "date": target_date.isoformat(),
        "status": status,
        "covered": ledger["covered"],
        "is_partial": ledger["is_partial"] or target_date == today_local,
        "ledger": ledger,
        "ticket_ids": ticket_ids,
        "earliest_label": timezone.localtime(coverage.earliest_at).strftime("%d/%m/%Y %H:%M"),
        "through_label": timezone.localtime(coverage.through).strftime("%d/%m/%Y %H:%M"),
    }


def reconstructed_backlog_at(*, user, links, filters, target_dt, apply_filters):
    """Return exact reconstructed NOC backlog at a specific past timestamp, or explicit coverage gap."""
    coverage = OTRSBacklogHistory.objects.filter(queue_name=NOC_HISTORY_SCOPE).first()
    if coverage is None:
        return {
            "available": False,
            "covered": False,
            "message": "Histórico de eventos OTRS ainda não sincronizado.",
            "requested_at": timezone.localtime(target_dt).isoformat(),
            "requested_label": timezone.localtime(target_dt).strftime("%d/%m/%Y %H:%M"),
        }
    earliest_local = timezone.localtime(coverage.earliest_at).strftime("%d/%m/%Y %H:%M")
    through_local = timezone.localtime(coverage.through).strftime("%d/%m/%Y %H:%M")
    req_local = timezone.localtime(target_dt)
    if target_dt < coverage.earliest_at or target_dt > coverage.through:
        return {
            "available": False,
            "covered": False,
            "earliest_at": coverage.earliest_at.isoformat(),
            "earliest_label": earliest_local,
            "through": coverage.through.isoformat(),
            "through_label": through_local,
            "requested_at": req_local.isoformat(),
            "requested_label": req_local.strftime("%d/%m/%Y %H:%M"),
            "message": f"Horário consultado ({req_local.strftime('%d/%m/%Y %H:%M')}) fora da cobertura de eventos OTRS ({earliest_local} até {through_local}).",
        }

    intervals, active = _scoped_intervals(coverage, user=user, links=links, filters=filters, apply_filters=apply_filters)
    at = Q(started_at__lt=target_dt, ended_at__gte=target_dt)
    known_filter = active & at
    counts = intervals.aggregate(
        total=Count("ticket_external_id", distinct=True, filter=known_filter),
        open_count=Count("ticket_external_id", distinct=True, filter=known_filter & Q(business_status="OPEN")),
        pending_count=Count("ticket_external_id", distinct=True, filter=known_filter & Q(business_status="PENDING")),
        over_24h=Count(
            "ticket_external_id", distinct=True,
            filter=known_filter & Q(source_created_at__lte=target_dt - timedelta(hours=24)),
        ),
        over_72h=Count(
            "ticket_external_id", distinct=True,
            filter=known_filter & Q(source_created_at__lte=target_dt - timedelta(hours=72)),
        ),
        unknown_tickets=Count("ticket_external_id", distinct=True, filter=at & Q(known=False)),
    )
    unknown = counts["unknown_tickets"] or 0
    return {
        "available": unknown == 0,
        "covered": True,
        "total": None if unknown else (counts["total"] or 0),
        "open": None if unknown else (counts["open_count"] or 0),
        "pending": None if unknown else (counts["pending_count"] or 0),
        "over_24h": None if unknown else (counts["over_24h"] or 0),
        "over_72h": None if unknown else (counts["over_72h"] or 0),
        "unknown_tickets": unknown,
        "requested_at": req_local.isoformat(),
        "requested_label": req_local.strftime("%d/%m/%Y %H:%M"),
        "earliest_at": coverage.earliest_at.isoformat(),
        "earliest_label": earliest_local,
        "through": coverage.through.isoformat(),
        "through_label": through_local,
        "source": "OTRS ticket_history: estados, filas e procedência",
        "message": (
            f"Há {unknown} ticket(s) com estado indeterminado neste instante."
            if unknown else
            f"Observado em {req_local.strftime('%d/%m/%Y %H:%M')} (reconstruído por eventos OTRS)."
        ),
    }
