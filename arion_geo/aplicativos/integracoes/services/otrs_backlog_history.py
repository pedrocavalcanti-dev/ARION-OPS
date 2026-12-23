"""Read-only lifecycle extraction. Never infer a past state from today's mirror."""
from collections import Counter, defaultdict
from datetime import timezone as utc_timezone
import re

from django.db import transaction
from django.utils import timezone

from ..models import OTRSBacklogHistory, OTRSBacklogInterval
from ..otrs_queues import NOC_QUEUE_NAMES, NOC_HISTORY_SCOPE
from .otrs_status import BACKLOG_STATUSES, status_for_external_state
from .otrs_sync import normalize_responsibility
from .sync_common import source_datetime

FIELD = "RvalidacaoProcedenteImprocedente"
CHANGE = re.compile(r"^%%FieldName%%" + FIELD + r"%%Value%%(.*?)%%OldValue%%(.*)$", re.DOTALL)


def coverage_datetime(value):
    """UTC_TIMESTAMP is UTC; lifecycle DATETIME fields use OTRS local time."""
    return timezone.make_aware(value, utc_timezone.utc) if timezone.is_naive(value) else value


def classification_change(value):
    match = CHANGE.fullmatch(value or "")
    if not match:
        raise ValueError("Formato de procedência histórica desconhecido; cobertura anterior preservada.")
    new, old = match.groups()
    if any(v.strip().casefold() not in {"", "procedente", "improcedente"} for v in (new, old)):
        raise ValueError("Procedência histórica desconhecida; cobertura anterior preservada.")
    return normalize_responsibility(old), normalize_responsibility(new)


def reconstruct_ticket(ticket, events, *, queue_id, through):
    """Build half-open intervals; gaps before first evidence remain unknown.

    All transition IDs are deduplicated. The old classification in the first
    dynamic-field change establishes its baseline, never its present-day value.
    """
    created = ticket["created_at"]
    queue_ids = {queue_id} if isinstance(queue_id, int) else set(queue_id)
    unique = {}
    for event in events:
        if event["id"] in unique and unique[event["id"]] != event:
            raise ValueError("Eventos históricos conflitantes para o mesmo identificador.")
        unique[event["id"]] = event
    events = sorted((e for e in unique.values() if created <= e["at"] <= through),
                    key=lambda e: (e["at"], e["id"]))
    changes = [e["classification"] for e in events if e.get("classification") is not None]
    responsibility = changes[0][0] if changes else ticket.get("responsibility", "INDETERMINADO")
    # A filled current field with no transition cannot establish when it began.
    classification_known = bool(changes) or responsibility == "INDETERMINADO"
    result = []

    def append(start, end, *, event=None, known=False):
        if end <= start:
            return
        state = event["status"] if event else ""
        if known and (event["queue_id"] not in queue_ids or state not in BACKLOG_STATUSES
                      or responsibility == "IMPROCEDENTE"):
            return
        result.append({"ticket_external_id": ticket["id"], "source_event_id": event["id"] if event else 0,
                       "source_created_at": created, "started_at": start, "ended_at": end,
                       "known": known, "business_status": state,
                       "external_state_name": event.get("state_name", "") if event else "",
                       "queue_name": event.get("queue_name", "") if event else "",
                       "responsibility": responsibility if known else ""})

    append(created, events[0]["at"] if events else through)
    for index, event in enumerate(events):
        change = event.get("classification")
        if change:
            if change[0] != responsibility:
                # Do not silently bridge a missing classification transition.
                raise ValueError("Histórico de procedência descontínuo; cobertura anterior preservada.")
            responsibility = change[1]
            classification_known = True
        end = events[index + 1]["at"] if index + 1 < len(events) else through
        known = classification_known
        if index == len(events) - 1:
            known = known and event["queue_id"] == ticket["queue_id"] and event["state_id"] == ticket["state_id"]
            known = known and responsibility == ticket.get("responsibility", "INDETERMINADO")
        append(event["at"], end, event=event, known=known)
    return result


def _read_history_api(client, *, existing_coverage=None, safety_window=300):
    """Reconstruct NOC backlog intervals via ServiceUp GenericInterface API.

    When existing_coverage is present, performs an exact incremental update:
    - Preserves immutable historical intervals for closed/exited tickets untouched
      since existing_coverage.through.
    - Re-fetches and reconstructs all tickets modified since (through - safety_window),
      all tickets with an active/unknown tail interval reaching existing_coverage.through,
      and any NOC tickets missing from existing_coverage.
    When existing_coverage is absent, performs a full NOC reconstruction via API.
    """
    from datetime import timedelta
    from ..models import OTRSTicket
    from ..otrs_queues import KNOWN_QUEUE_IDS
    from .otrs_api_sync import (
        FULL_SEARCH_LIMIT,
        _dynamic_field_map,
        _df_scalar,
        _number,
        _otrs_local_naive_str,
        learn_dimensions_from_local_and_api,
    )

    through = timezone.now()
    queue_ids = tuple(KNOWN_QUEUE_IDS[name] for name in NOC_QUEUE_NAMES)
    queue_names = {KNOWN_QUEUE_IDS[name]: name for name in NOC_QUEUE_NAMES}

    noc_current_ids = set()
    for qname in NOC_QUEUE_NAMES:
        found = client.ticket_search({
            "Queues": [qname],
            "ArchiveFlags": ["y", "n"],
            "Limit": FULL_SEARCH_LIMIT,
        })
        if len(found) >= FULL_SEARCH_LIMIT:
            raise ValueError("Busca histórica NOC atingiu o limite máximo; cobertura anterior preservada.")
        noc_current_ids.update(found)
    if not noc_current_ids:
        raise ValueError("População histórica NOC vazia; cobertura anterior preservada.")

    # Decide incremental vs full rebuild
    if existing_coverage is not None and existing_coverage.through is not None:
        old_through = existing_coverage.through
        since_str = _otrs_local_naive_str(old_through - timedelta(seconds=safety_window))
        changed_ids = set(client.ticket_search({
            "TicketChangeTimeNewerDate": since_str,
            "Limit": 10000,
        }))
        if len(changed_ids) >= 10000:
            raise ValueError("Delta histórico de backlog excedeu limite; cobertura anterior preservada.")

        # Any ticket whose interval touched old_through must be re-evaluated up to new `through`.
        tail_ids = set(
            existing_coverage.intervals.filter(ended_at__gte=old_through - timedelta(seconds=1))
            .values_list("ticket_external_id", flat=True)
            .distinct()
        )
        known_in_coverage = set(
            existing_coverage.intervals.values_list("ticket_external_id", flat=True).distinct()
        )
        known_local_support = set(
            OTRSTicket.objects.filter(has_support_history=True).values_list("external_id", flat=True)
        )
        # Only tickets newly added since old_through or not in local mirror yet
        newly_created_noc = noc_current_ids - known_local_support
        # Check changed tickets: keep those in NOC queues, in coverage, in local support, or tail_ids
        candidate_ids = sorted(tail_ids | newly_created_noc | changed_ids)
        incremental = True
    else:
        known_local_support = set(
            OTRSTicket.objects.filter(has_support_history=True).values_list("external_id", flat=True)
        )
        candidate_ids = sorted(noc_current_ids | known_local_support)
        incremental = False

    # Fetch tickets and histories in bounded batches
    raw_tickets = client.ticket_get(candidate_ids, dynamic_fields=True, all_articles=False, extended=False) if candidate_ids else []
    tickets_by_id = {_number(t.get("TicketID")): t for t in raw_tickets if _number(t.get("TicketID"))}
    if not incremental and len(tickets_by_id) < len(candidate_ids):
        missing = len(candidate_ids) - len(tickets_by_id)
        raise ValueError(f"Histórico com {missing} tickets ausentes na API; cobertura anterior preservada.")

    histories_by_id = client.ticket_history_get(sorted(tickets_by_id.keys())) if tickets_by_id else {}
    _q_map, state_info = learn_dimensions_from_local_and_api(raw_tickets, histories_by_id)

    rebuilt_intervals = []
    rebuilt_ticket_ids = set()
    diagnostics = Counter()
    earliest = existing_coverage.earliest_at if (incremental and existing_coverage.earliest_at) else through

    field_prefix = f"%%FieldName%%{FIELD}%%Value%%"
    transition_types = {"NewTicket", "Move", "StateUpdate", "Merged"}

    for tid, tk in tickets_by_id.items():
        raw_hist = histories_by_id.get(tid, [])
        qid_curr = _number(tk.get("QueueID")) or 0
        # In incremental mode, skip unfiltered changed tickets that never touched NOC queues
        touched_noc = (qid_curr in queue_ids) or any(_number(ev.get("QueueID")) in queue_ids for ev in raw_hist)
        if incremental and not touched_noc and tid not in tail_ids:
            continue

        rebuilt_ticket_ids.add(tid)
        created = source_datetime(tk.get("Created"))
        if not created:
            raise ValueError("Criação de ticket ausente na resposta da API.")
        # Allow minor clock skew (up to 5 min) between ARION host and OTRS server
        if created > through:
            through = created
        earliest = min(earliest, created)

        dfs = _dynamic_field_map(tk)
        resp_norm = normalize_responsibility(_df_scalar(dfs, FIELD))
        ticket_obj = {
            "id": tid,
            "created_at": created,
            "queue_id": qid_curr,
            "state_id": _number(tk.get("StateID")) or 0,
            "responsibility": resp_norm,
        }

        events = []
        last_idx = len(raw_hist) - 1
        for idx, ev in enumerate(raw_hist):
            htype = str(ev.get("HistoryType") or "")
            raw_name = str(ev.get("Name") or "")
            is_class_change = htype == "TicketDynamicFieldUpdate" and raw_name.startswith(field_prefix)
            if not (htype in transition_types or idx == 0 or idx == last_idx or is_class_change):
                continue
            at = source_datetime(ev.get("CreateTime"))
            ev_sid = _number(ev.get("StateID"))
            ev_qid = _number(ev.get("QueueID"))
            if not at or ev_sid is None or ev_qid is None:
                raise ValueError("Evento sem timestamp/estado verificável na API.")
            if at > through:
                through = at
            sname = (state_info.get(ev_sid) or ("", ""))[0] or f"State #{ev_sid}"
            # Preserve exact OTRS history order using 1-based array index as event id
            event_dict = {
                "id": idx + 1,
                "at": at,
                "queue_id": ev_qid,
                "queue_name": queue_names.get(ev_qid, ""),
                "state_id": ev_sid,
                "state_name": sname,
                "status": status_for_external_state(sname),
            }
            if is_class_change:
                event_dict["classification"] = classification_change(raw_name)
            events.append(event_dict)

        ticket_intervals = reconstruct_ticket(ticket_obj, events, queue_id=queue_ids, through=through)
        rebuilt_intervals.extend(ticket_intervals)
        diagnostics["tickets"] += 1
        diagnostics["events"] += len(events)
        diagnostics["tickets_without_events"] += int(not events)
        diagnostics["unknown_intervals"] += sum(not i["known"] for i in ticket_intervals)

    return {
        "incremental": incremental,
        "rebuilt_ticket_ids": rebuilt_ticket_ids,
        "through": through,
        "earliest_at": earliest,
        "intervals": rebuilt_intervals,
        "diagnostics": {
            **dict(diagnostics),
            "queues": list(NOC_QUEUE_NAMES),
            "source_mode": "serviceup_api",
            "incremental": incremental,
            "http_requests": getattr(client, "requests_count", 0),
        },
    }


def read_history(client, *, existing_coverage=None):
    """Capture a consistent source transaction or incremental API history."""
    if hasattr(client, "ticket_search") and hasattr(client, "ticket_get"):
        return _read_history_api(client, existing_coverage=existing_coverage)

    intervals, diagnostics = [], Counter()
    with client.read_only_snapshot():
        tables = ("ticket", "ticket_history", "ticket_history_type", "ticket_state", "queue", "dynamic_field", "dynamic_field_value")
        engines = client.execute_select(
            "SELECT TABLE_NAME AS table_name, ENGINE AS engine FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN (%s,%s,%s,%s,%s,%s,%s)", tables)
        if len(engines) != len(tables) or any(str(r["engine"]).casefold() != "innodb" for r in engines):
            raise ValueError("Origem sem tabelas transacionais verificáveis; cobertura anterior preservada.")
        through = coverage_datetime(client.execute_select("SELECT UTC_TIMESTAMP() AS observed_at")[0]["observed_at"])
        queues = client.execute_select("SELECT id, name FROM queue WHERE name IN (%s,%s)", NOC_QUEUE_NAMES)
        if len(queues) != len(NOC_QUEUE_NAMES) or {r["name"] for r in queues} != set(NOC_QUEUE_NAMES):
            raise ValueError("Filas NOC exatas não encontradas de forma única.")
        queue_ids = tuple(int(row["id"]) for row in queues)
        queue_names = {int(row["id"]): row["name"] for row in queues}
        states = {int(r["id"]): r["name"] for r in client.execute_select("SELECT id, name FROM ticket_state")}
        types = {r["name"]: int(r["id"]) for r in client.execute_select("SELECT id, name FROM ticket_history_type")}
        if not {"NewTicket", "Move", "StateUpdate", "TicketDynamicFieldUpdate", "Merged"}.issubset(types):
            raise ValueError("Tipos necessários de histórico OTRS ausentes.")
        fields = client.execute_select("SELECT id FROM dynamic_field WHERE name=%s AND object_type=%s", (FIELD, "Ticket"))
        if len(fields) != 1:
            raise ValueError("Campo de procedência OTRS ausente ou ambíguo.")
        candidates = client.execute_select(
            "SELECT DISTINCT ticket_id AS id FROM ticket_history WHERE queue_id IN (%s,%s) "
            "UNION SELECT id FROM ticket WHERE queue_id IN (%s,%s)", (*queue_ids, *queue_ids))
        ids = sorted({int(r["id"]) for r in candidates})
        if not ids:
            raise ValueError("População histórica NOC vazia; cobertura anterior preservada.")
        earliest = through
        for offset in range(0, len(ids), 300):
            batch = ids[offset:offset + 300]
            marks = ",".join(["%s"] * len(batch))
            tickets = client.execute_select(
                f"SELECT t.id, t.create_time, t.queue_id, t.ticket_state_id, d.value_text AS responsibility "
                f"FROM ticket t LEFT JOIN dynamic_field_value d ON d.object_id=t.id AND d.field_id=%s "
                f"WHERE t.id IN ({marks})", (fields[0]["id"], *batch))
            bounds = client.execute_select(
                f"SELECT ticket_id, MIN(id) AS first_id, MAX(id) AS last_id FROM ticket_history "
                f"WHERE ticket_id IN ({marks}) GROUP BY ticket_id", batch)
            edge_ids = sorted({int(r[k]) for r in bounds for k in ("first_id", "last_id")})
            if not edge_ids:
                edge_ids = [0]
            edge_marks = ",".join(["%s"] * len(edge_ids))
            transitions = [types[k] for k in ("NewTicket", "Move", "StateUpdate", "Merged")]
            dynamic = types["TicketDynamicFieldUpdate"]
            raw_events = client.execute_select(
                "SELECT id, ticket_id, queue_id, state_id, create_time, "
                "CASE WHEN history_type_id=%s AND name LIKE %s THEN name ELSE NULL END AS classification_change "
                f"FROM ticket_history WHERE ticket_id IN ({marks}) AND "
                f"(history_type_id IN (%s,%s,%s,%s) OR id IN ({edge_marks}) "
                "OR (history_type_id=%s AND name LIKE %s)) ORDER BY ticket_id, create_time, id",
                (dynamic, f"%%FieldName%%{FIELD}%%Value%%" + "%", *batch, *transitions, *edge_ids,
                 dynamic, f"%%FieldName%%{FIELD}%%Value%%" + "%"))
            events_by_ticket = defaultdict(list)
            for row in raw_events:
                at = source_datetime(row["create_time"])
                if not at or int(row["state_id"]) not in states:
                    raise ValueError("Evento sem timestamp/estado verificável.")
                state_name = states[int(row["state_id"])]
                event = {"id": int(row["id"]), "at": at, "queue_id": int(row["queue_id"]),
                         "queue_name": queue_names.get(int(row["queue_id"]), ""),
                         "state_id": int(row["state_id"]), "state_name": state_name,
                         "status": status_for_external_state(state_name)}
                if row["classification_change"] is not None:
                    event["classification"] = classification_change(row["classification_change"])
                events_by_ticket[int(row["ticket_id"])].append(event)
            for row in tickets:
                created = source_datetime(row["create_time"])
                if not created or created > through:
                    raise ValueError("Criação de ticket fora da cobertura histórica.")
                earliest = min(earliest, created)
                ticket = {"id": int(row["id"]), "created_at": created, "queue_id": int(row["queue_id"]),
                          "state_id": int(row["ticket_state_id"]),
                          "responsibility": normalize_responsibility(row["responsibility"])}
                events = events_by_ticket[ticket["id"]]
                ticket_intervals = reconstruct_ticket(ticket, events, queue_id=queue_ids, through=through)
                intervals.extend(ticket_intervals)
                diagnostics["tickets"] += 1
                diagnostics["events"] += len(events)
                diagnostics["tickets_without_events"] += int(not events)
                diagnostics["unknown_intervals"] += sum(not i["known"] for i in ticket_intervals)
            diagnostics["missing_source_tickets"] += len(batch) - len(tickets)
        # A dangling history identity could be a purged ticket: don't publish
        # an apparently complete population by silently dropping it.
        if diagnostics["missing_source_tickets"]:
            raise ValueError("Histórico com tickets ausentes na origem; cobertura anterior preservada.")
    return {"through": through, "earliest_at": earliest, "intervals": intervals,
            "diagnostics": {**dict(diagnostics), "queues": list(NOC_QUEUE_NAMES)}}


def sync_history(client, *, full_rebuild=False):
    existing_coverage = (
        None if full_rebuild
        else OTRSBacklogHistory.objects.filter(queue_name=NOC_HISTORY_SCOPE).first()
    )
    if hasattr(client, "ticket_search") and hasattr(client, "ticket_get"):
        data = read_history(client, existing_coverage=existing_coverage)
    else:
        data = read_history(client)
    incremental = bool(data.get("incremental"))
    rebuilt_ticket_ids = data.get("rebuilt_ticket_ids") or set()
    with transaction.atomic():
        coverage, _ = OTRSBacklogHistory.objects.select_for_update().get_or_create(
            queue_name=NOC_HISTORY_SCOPE, defaults={"earliest_at": data["earliest_at"], "through": data["through"]})
        if incremental:
            if rebuilt_ticket_ids:
                coverage.intervals.filter(ticket_external_id__in=list(rebuilt_ticket_ids)).delete()
            if data["intervals"]:
                OTRSBacklogInterval.objects.bulk_create([
                    OTRSBacklogInterval(coverage=coverage, **interval) for interval in data["intervals"]
                ], batch_size=300)
            coverage.earliest_at = min(coverage.earliest_at, data["earliest_at"]) if coverage.earliest_at else data["earliest_at"]
            coverage.through = data["through"]
            coverage.ticket_count = max(coverage.ticket_count, coverage.intervals.values("ticket_external_id").distinct().count())
            coverage.event_count = max(coverage.event_count, data["diagnostics"].get("events", 0))
            coverage.diagnostics = {**(coverage.diagnostics or {}), **data["diagnostics"]}
            coverage.save()
            total_intervals = coverage.intervals.count()
        else:
            coverage.intervals.all().delete()
            OTRSBacklogInterval.objects.bulk_create([
                OTRSBacklogInterval(coverage=coverage, **interval) for interval in data["intervals"]
            ], batch_size=300)
            coverage.earliest_at, coverage.through = data["earliest_at"], data["through"]
            coverage.ticket_count = data["diagnostics"]["tickets"]
            coverage.event_count = data["diagnostics"]["events"]
            coverage.diagnostics = data["diagnostics"]
            coverage.save()
            total_intervals = len(data["intervals"])
    return {**data["diagnostics"], "intervals": total_intervals, "through": data["through"].isoformat()}
