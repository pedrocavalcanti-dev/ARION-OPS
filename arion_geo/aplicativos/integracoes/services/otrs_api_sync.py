"""ServiceUp / OTRS GenericInterface API synchronization adapter for OTRSSyncService.

Replaces remote MySQL OTRS queries with read-only GenericInterface operations
(TicketSearch, TicketGet, TicketHistoryGet) while preserving 100% parity with
local mirror models, state mappings, dynamic fields, Ticket-ConfigItem links,
official lifecycle events, checkpoints, and snapshots.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
import hashlib
import logging
import re
import time

from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from aplicativos.integracoes.models import (
    CMDBLinkMirror,
    OTRSStateMapping,
    OTRSTicket,
    OTRSTicketConfigItem,
    OTRSTicketEvent,
)
from aplicativos.integracoes.otrs_queues import (
    COCKPIT_QUEUE_NAMES,
    KNOWN_QUEUE_IDS,
    KNOWN_QUEUE_NAMES_BY_ID,
    NOC_QUEUE_NAMES,
    TRIAGE_QUEUE_NAME,
)
from .otrs_status import BUSINESS_OPEN_STATUSES, status_for_external_state
from .sync_common import clean, normalized_name, source_datetime

logger = logging.getLogger(__name__)

OPEN_STATUSES = set(BUSINESS_OPEN_STATUSES)
FULL_SEARCH_LIMIT = 50000
FAST_SEARCH_LIMIT = 5000

# ServiceUp ConfigItem dynamic fields that back DependsOn Ticket-ConfigItem links.
CONFIG_ITEM_DYNAMIC_FIELDS = ("AtivodeRede2", "AtivoRede")
_DF_CI_HISTORY_RE = re.compile(
    r"^%%FieldName%%(AtivodeRede2|AtivoRede)%%Value%%(.*?)%%OldValue%%(.*)$",
    re.DOTALL,
)
_MOVE_HISTORY_RE = re.compile(r"^%%(.*?)%%(\d+)%%(.*?)%%(\d+)$", re.DOTALL)
_STATE_UPDATE_RE = re.compile(r"^%%(.*?)%%(.*?)%%$", re.DOTALL)
_NEW_TICKET_RE = re.compile(r"^%%([^%]+)%%(.*?)%%(.*?)%%(.*?)%%(\d+)$", re.DOTALL)
_LIFECYCLE_TYPES = frozenset({"NewTicket", "Move", "StateUpdate", "Merged"})

# Synthetic event external_id namespace: disjoint from MySQL ticket_history.id
# (~10^7) and strictly below JS Number.MAX_SAFE_INTEGER (9.007e15).
_SYNTHETIC_EVENT_BASE = 8_000_000_000_000_000
_SYNTHETIC_EVENT_MOD = 900_000_000_000_000


def _number(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _otrs_local_naive_str(value) -> str:
    if value is None:
        return ""
    if timezone.is_aware(value):
        value = timezone.localtime(value, timezone.get_default_timezone())
    return value.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _dynamic_field_map(ticket: dict) -> dict:
    result = {}
    for entry in ticket.get("DynamicField") or ():
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("Name") or "").strip()
        if not name:
            continue
        value = entry.get("Value")
        if value not in (None, "", []):
            result[name] = value
    return result


def _df_scalar(dfs: dict, name: str) -> str:
    value = dfs.get(name)
    if isinstance(value, list):
        value = value[0] if value else ""
    return clean(value)


def _df_ci_ids(value) -> list[str]:
    if value in (None, "", []):
        return []
    raw_values = value if isinstance(value, (list, tuple)) else [value]
    result = []
    for item in raw_values:
        for token in re.split(r"[,;\s]+", str(item or "").strip()):
            if token.isdigit() and token not in result:
                result.append(token)
    return result


def extract_ticket_ci_relations(ticket: dict, history_entries: list[dict]) -> list[dict]:
    """Extract Ticket-ConfigItem relations from DynamicFields + TicketHistory.

    In ServiceUp OTRS, selecting a ConfigItem in AtivodeRede2 / AtivoRede
    creates a DependsOn link_relation. Reading both current values and
    TicketDynamicFieldUpdate history preserves 100% parity including multi-CI
    and later-cleared fields, plus exact earliest creation timestamp.
    """
    tid = _number(ticket.get("TicketID"))
    if tid is None:
        return []
    dfs = _dynamic_field_map(ticket)
    first_seen: dict[str, object] = {}

    # 1. History first so we capture the exact earliest creation time of each CI link
    for entry in history_entries or ():
        if str(entry.get("HistoryType") or "") != "TicketDynamicFieldUpdate":
            continue
        match = _DF_CI_HISTORY_RE.fullmatch(str(entry.get("Name") or ""))
        if not match:
            continue
        ev_at = source_datetime(entry.get("CreateTime"))
        for group_val in (match.group(2), match.group(3)):
            for ci_id in _df_ci_ids(group_val):
                existing_at = first_seen.get(ci_id)
                if ci_id not in first_seen or (ev_at and (existing_at is None or ev_at < existing_at)):
                    first_seen[ci_id] = ev_at

    # 2. Current DynamicField values (fallback timestamp = ticket Created)
    created_at = source_datetime(ticket.get("Created"))
    for field_name in CONFIG_ITEM_DYNAMIC_FIELDS:
        for ci_id in _df_ci_ids(dfs.get(field_name)):
            if ci_id not in first_seen:
                first_seen[ci_id] = created_at

    return [
        {
            "ticket_id": tid,
            "config_item_id": ci_id,
            "relation_type": "DependsOn",
            "relation_state": "Valid",
            "source_created_at": first_seen[ci_id],
        }
        for ci_id in sorted(first_seen.keys(), key=lambda x: (int(x) if x.isdigit() else 0, x))
    ]


def learn_dimensions_from_local_and_api(tickets: list[dict], histories_by_tid: dict[int, list[dict]]):
    """Build QueueID->name and StateID->(name, type) maps without any remote SQL."""
    queue_names: dict[int, str] = dict(KNOWN_QUEUE_NAMES_BY_ID)
    state_info: dict[int, tuple[str, str]] = {}

    # Seed from local mirror caches
    for sm in OTRSStateMapping.objects.all().only("external_state_id", "external_name", "external_type"):
        state_info[int(sm.external_state_id)] = (sm.external_name, sm.external_type)
    for row in OTRSTicket.objects.values("queue_external_id", "queue_name").distinct():
        qid = _number(row.get("queue_external_id"))
        qname = clean(row.get("queue_name"))
        if qid is not None and qname:
            queue_names.setdefault(qid, qname)
    for row in OTRSTicketEvent.objects.values("queue_external_id", "queue_name").distinct():
        qid = _number(row.get("queue_external_id"))
        qname = clean(row.get("queue_name"))
        if qid is not None and qname:
            queue_names.setdefault(qid, qname)

    # Enrich authoritatively from fresh API TicketGet responses
    for tk in tickets or ():
        qid = _number(tk.get("QueueID"))
        qname = clean(tk.get("Queue"))
        if qid is not None and qname:
            queue_names[qid] = qname
        sid = _number(tk.get("StateID"))
        sname = clean(tk.get("State"))
        stype = clean(tk.get("StateType"))
        if sid is not None and sname:
            prev_name, prev_type = state_info.get(sid, ("", ""))
            state_info[sid] = (sname, stype or prev_type)

    # Enrich from TicketHistory structured Name payloads (NewTicket, Move, StateUpdate)
    for entries in (histories_by_tid or {}).values():
        for ev in entries:
            htype = str(ev.get("HistoryType") or "")
            raw_name = str(ev.get("Name") or "")
            qid = _number(ev.get("QueueID"))
            sid = _number(ev.get("StateID"))
            if htype == "Move":
                m = _MOVE_HISTORY_RE.fullmatch(raw_name)
                if m:
                    new_q, new_qid, old_q, old_qid = m.group(1), _number(m.group(2)), m.group(3), _number(m.group(4))
                    if new_qid is not None and clean(new_q):
                        queue_names.setdefault(new_qid, clean(new_q))
                    if old_qid is not None and clean(old_q):
                        queue_names.setdefault(old_qid, clean(old_q))
            elif htype == "NewTicket":
                m = _NEW_TICKET_RE.fullmatch(raw_name)
                if m:
                    nq, ns = clean(m.group(2)), clean(m.group(4))
                    if qid is not None and nq:
                        queue_names.setdefault(qid, nq)
                    if sid is not None and ns:
                        state_info.setdefault(sid, (ns, ""))
            elif htype == "StateUpdate":
                m = _STATE_UPDATE_RE.fullmatch(raw_name)
                if m:
                    new_state = clean(m.group(2))
                    if sid is not None and new_state:
                        state_info.setdefault(sid, (new_state, ""))

    return queue_names, state_info


def _synthetic_event_external_id(ticket_id: int, event_type: str, occurred_at, queue_id: int, state_id: int, ordinal: int) -> int:
    key = f"{ticket_id}|{event_type}|{occurred_at.isoformat()}|{queue_id}|{state_id}|{ordinal}"
    digest = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:14], 16)
    return _SYNTHETIC_EVENT_BASE + (digest % _SYNTHETIC_EVENT_MOD)


def extract_lifecycle_events_api(histories_by_tid: dict[int, list[dict]], queue_names: dict[int, str], state_info: dict[int, tuple[str, str]]) -> list[dict]:
    """Convert API TicketHistory entries into canonical OTRSTicketEvent dicts."""
    events = []
    for tid, entries in (histories_by_tid or {}).items():
        ordinal_counter = Counter()
        for ev in entries:
            htype = str(ev.get("HistoryType") or "")
            if htype not in _LIFECYCLE_TYPES:
                continue
            at = source_datetime(ev.get("CreateTime"))
            qid = _number(ev.get("QueueID"))
            sid = _number(ev.get("StateID"))
            if not at or qid is None or sid is None:
                continue
            qname = queue_names.get(qid) or f"Queue #{qid}"
            sname = (state_info.get(sid) or ("", ""))[0] or f"State #{sid}"
            nat_key = (tid, htype, at, qid, sid)
            ordinal = ordinal_counter[nat_key]
            ordinal_counter[nat_key] += 1
            events.append({
                "ticket_external_id": tid,
                "event_type": htype,
                "occurred_at": at,
                "queue_external_id": qid,
                "queue_name": clean(qname, 250),
                "external_state_id": sid,
                "external_state_name": clean(sname, 250),
                "business_status": status_for_external_state(sname),
                "_ordinal": ordinal,
            })
    return events


def upsert_api_events_idempotent(events: list[dict], ticket_map: dict[int, OTRSTicket]):
    """Idempotently upsert API lifecycle events without duplicating MySQL-era rows.

    Existing OTRSTicketEvent rows (including those originally imported via MySQL
    with original ticket_history.id values) are matched by their natural semantic
    key (ticket_id, event_type, occurred_at, queue_external_id, external_state_id)
    in ordinal order and preserved untouched. Only genuinely new events receive a
    deterministic synthetic external_id.
    """
    if not events or not ticket_map:
        return
    ticket_pks = [t.pk for t in ticket_map.values() if t.pk is not None]
    if not ticket_pks:
        return

    existing_by_key: dict[tuple, list[OTRSTicketEvent]] = defaultdict(list)
    used_external_ids: set[int] = set()
    for offset in range(0, len(ticket_pks), 400):
        batch_pks = ticket_pks[offset:offset + 400]
        for row in OTRSTicketEvent.objects.filter(ticket_id__in=batch_pks).order_by("occurred_at", "external_id"):
            used_external_ids.add(row.external_id)
            nat_key = (row.ticket_id, row.event_type, row.occurred_at, row.queue_external_id, row.external_state_id)
            existing_by_key[nat_key].append(row)

    to_create = []
    for ev in events:
        ticket_obj = ticket_map.get(ev["ticket_external_id"])
        if ticket_obj is None or ticket_obj.pk is None:
            continue
        ordinal = ev.get("_ordinal", 0)
        nat_key = (ticket_obj.pk, ev["event_type"], ev["occurred_at"], ev["queue_external_id"], ev["external_state_id"])
        existing_list = existing_by_key.get(nat_key) or []
        if ordinal < len(existing_list):
            # Already mirrored (MySQL or previous API sync) — preserve intact!
            continue
        ext_id = _synthetic_event_external_id(
            ev["ticket_external_id"], ev["event_type"], ev["occurred_at"],
            ev["queue_external_id"], ev["external_state_id"], ordinal,
        )
        while ext_id in used_external_ids:
            ext_id += 1
        used_external_ids.add(ext_id)
        to_create.append(OTRSTicketEvent(
            external_id=ext_id,
            ticket_id=ticket_obj.pk,
            event_type=ev["event_type"],
            occurred_at=ev["occurred_at"],
            queue_external_id=ev["queue_external_id"],
            queue_name=ev["queue_name"],
            external_state_id=ev["external_state_id"],
            external_state_name=ev["external_state_name"],
            business_status=ev["business_status"],
        ))
    if to_create:
        OTRSTicketEvent.objects.bulk_create(to_create, batch_size=400, ignore_conflicts=True)


def run_otrs_api_sync(
    service,
    *,
    requested_queue_names: tuple[str, ...],
    apply: bool = False,
    changed_since=None,
    safety_window: int = 120,
    ticket_ids=None,
    last_full_success_at=None,
    force_full_fetch: bool = False,
):
    """Execute FULL, FAST, or targeted OTRS sync purely via ServiceUpClient."""
    from .otrs_sync import normalize_responsibility, _NullContext

    started = time.perf_counter()
    requests_before = getattr(service.client, "requests_count", 0)
    now = timezone.now()
    is_incremental = changed_since is not None
    requested_set = set(requested_queue_names)

    # Resolve canonical queue IDs (seeded from KNOWN_QUEUE_IDS + local mirror)
    local_queue_id_map = dict(KNOWN_QUEUE_IDS)
    for row in OTRSTicket.objects.filter(queue_name__in=requested_queue_names).values("queue_name", "queue_external_id").distinct():
        if row["queue_name"] and row["queue_external_id"]:
            local_queue_id_map.setdefault(row["queue_name"], int(row["queue_external_id"]))

    remote_queue_by_tid: dict[int, str] = {}
    remote_ids_by_queue: dict[str, list[int]] = {}
    disappeared_ids: set[int] = set()
    untouched_present_ids: set[int] = set()
    fetched_tickets: list[dict] = []
    histories_by_tid: dict[int, list[dict]] = {}

    if ticket_ids is not None:
        # Targeted batch mode (e.g., Triagem backfill)
        target_ids = list(dict.fromkeys(int(x) for x in ticket_ids if int(x) > 0))
        if target_ids:
            fetched_tickets = service.client.ticket_get(target_ids, dynamic_fields=True, all_articles=False, extended=True)
            returned_ids = {_number(t.get("TicketID")) for t in fetched_tickets}
            if returned_ids != set(target_ids):
                raise ValueError("Lote histórico incompleto; cursor preservado.")
            histories_by_tid = service.client.ticket_history_get(target_ids)
    elif is_incremental:
        # FAST incremental mode: unfiltered TicketChangeTimeNewerDate catches
        # changes in monitored queues, exits from monitored queues, AND brief Triagem passages.
        safety_cursor = changed_since - timedelta(seconds=safety_window)
        since_str = _otrs_local_naive_str(safety_cursor)
        logger.info(
            "OTRS API FAST cursor_internal=%s changed_since_otrs=%s safety_window=%ss",
            changed_since.isoformat(), since_str, safety_window,
        )
        changed_ids = service.client.ticket_search({
            "TicketChangeTimeNewerDate": since_str,
            "Limit": FAST_SEARCH_LIMIT,
        })
        if len(changed_ids) >= FAST_SEARCH_LIMIT:
            raise ValueError("Delta FAST atingiu limite de segurança; execute FULL para reconciliar.")
        known_filter = Q(is_present_in_queue=True, queue_name__in=requested_queue_names)
        if set(NOC_QUEUE_NAMES).issubset(requested_set):
            known_filter |= Q(has_support_history=True)
        known_ids = set(OTRSTicket.objects.filter(known_filter).values_list("external_id", flat=True))

        if changed_ids:
            all_changed_tickets = service.client.ticket_get(changed_ids, dynamic_fields=True, all_articles=False, extended=True)
            in_scope = []
            outside_candidates = []
            for tk in all_changed_tickets:
                tid = _number(tk.get("TicketID"))
                qname = clean(tk.get("Queue"))
                if qname in requested_set or tid in known_ids:
                    in_scope.append(tk)
                else:
                    outside_candidates.append(tk)

            # Check if any recently changed outside ticket briefly passed through Triagem/NOC
            check_triage = TRIAGE_QUEUE_NAME in requested_set and outside_candidates
            if check_triage:
                outside_ids = [_number(tk.get("TicketID")) for tk in outside_candidates if _number(tk.get("TicketID"))]
                outside_histories = service.client.ticket_history_get(outside_ids)
                triage_qid = local_queue_id_map.get(TRIAGE_QUEUE_NAME, 181)
                noc_qids = {local_queue_id_map.get(name) for name in NOC_QUEUE_NAMES if local_queue_id_map.get(name)}
                for tk in outside_candidates:
                    tid = _number(tk.get("TicketID"))
                    h_list = outside_histories.get(tid, [])
                    if any(_number(ev.get("QueueID")) == triage_qid or _number(ev.get("QueueID")) in noc_qids for ev in h_list):
                        in_scope.append(tk)
                        histories_by_tid[tid] = h_list

            fetched_tickets = in_scope
            need_hist_ids = [
                _number(tk.get("TicketID"))
                for tk in fetched_tickets
                if _number(tk.get("TicketID")) not in histories_by_tid
            ]
            if need_hist_ids:
                histories_by_tid.update(service.client.ticket_history_get(need_hist_ids))
    else:
        # FULL reconciliation mode: authoritative per-queue TicketSearch + smart diff fetch
        for qname in requested_queue_names:
            ids = service.client.ticket_search({
                "Queues": [qname],
                "ArchiveFlags": ["y", "n"],
                "Limit": FULL_SEARCH_LIMIT,
            })
            if len(ids) >= FULL_SEARCH_LIMIT:
                raise ValueError(
                    f"Busca FULL da fila '{qname}' atingiu o limite máximo ({FULL_SEARCH_LIMIT}); "
                    "reconciliação cancelada para preservar o snapshot anterior."
                )
            remote_ids_by_queue[qname] = ids
            for tid in ids:
                remote_queue_by_tid[tid] = qname
            service.progress(f"[OTRS API] Fila {qname}: {len(ids)} tickets encontrados.")

        remote_ids = set(remote_queue_by_tid.keys())
        local_rows = list(
            OTRSTicket.objects.values(
                "external_id", "queue_name", "queue_external_id", "is_present_in_queue", "source_changed_at",
            )
        )
        local_by_id = {int(r["external_id"]): r for r in local_rows}
        local_present_in_scope = {
            int(r["external_id"]): r["queue_name"]
            for r in local_rows
            if r["is_present_in_queue"] and r["queue_name"] in requested_set
        }

        new_ids = remote_ids - set(local_by_id.keys())
        returned_ids = {tid for tid in remote_ids if tid in local_by_id and not local_by_id[tid]["is_present_in_queue"]}
        moved_between_queues = {
            tid for tid in remote_ids
            if tid in local_present_in_scope and local_present_in_scope[tid] != remote_queue_by_tid[tid]
        }
        disappeared_ids = set(local_present_in_scope.keys()) - remote_ids

        # Also fetch any monitored tickets changed since last FULL (or last 60 min fallback)
        changed_in_scope: set[int] = set()
        if not force_full_fetch and local_present_in_scope:
            ref_since = last_full_success_at
            if ref_since is None:
                latest_local = max(
                    (r["source_changed_at"] for r in local_rows if r["source_changed_at"] and r["queue_name"] in requested_set),
                    default=None,
                )
                ref_since = latest_local
            if ref_since is not None:
                since_str = _otrs_local_naive_str(ref_since - timedelta(seconds=max(safety_window, 300)))
                changed_in_scope.update(service.client.ticket_search({
                    "Queues": list(requested_queue_names),
                    "TicketChangeTimeNewerDate": since_str,
                    "Limit": FULL_SEARCH_LIMIT,
                }))
            else:
                force_full_fetch = True

        if force_full_fetch or not local_present_in_scope:
            to_fetch = sorted(remote_ids | disappeared_ids)
        else:
            # Verify any ticket missing lifecycle events or newly changed
            to_fetch = sorted(new_ids | returned_ids | moved_between_queues | disappeared_ids | (changed_in_scope & remote_ids))

        untouched_present_ids = remote_ids - set(to_fetch)
        service.progress(
            f"[OTRS API] FULL reconciliação: total_remoto={len(remote_ids)}; "
            f"a_buscar={len(to_fetch)} (novos={len(new_ids)}, alterados={len(changed_in_scope & remote_ids)}, "
            f"movidos={len(moved_between_queues)}, saíram={len(disappeared_ids)}); inalterados_confirmados={len(untouched_present_ids)}."
        )

        if to_fetch:
            fetched_tickets = service.client.ticket_get(to_fetch, dynamic_fields=True, all_articles=False, extended=True)
            fetched_ids = {_number(t.get("TicketID")) for t in fetched_tickets}
            expected_present_fetch = set(to_fetch) - disappeared_ids
            if not expected_present_fetch.issubset(fetched_ids):
                missing_cnt = len(expected_present_fetch - fetched_ids)
                raise ValueError(
                    f"TicketGet retornou resposta incompleta ({missing_cnt} tickets ausentes); reconciliação cancelada."
                )
            histories_by_tid = service.client.ticket_history_get(sorted(fetched_ids))

    # Build authoritative dimensions (queues + states) without SQL
    queue_names_by_id, state_info = learn_dimensions_from_local_and_api(fetched_tickets, histories_by_tid)
    for tk in fetched_tickets:
        qid = _number(tk.get("QueueID"))
        qname = clean(tk.get("Queue"))
        if qid is not None and qname in requested_set:
            local_queue_id_map[qname] = qid

    queues = []
    for qname in requested_queue_names:
        qid = local_queue_id_map.get(qname)
        if qid is None:
            # Find reverse from queue_names_by_id
            qid = next((k for k, v in queue_names_by_id.items() if v == qname), None)
        if qid is None:
            raise ValueError(f"A fila exata '{qname}' não pôde ser resolvida.")
        queues.append((qid, qname))
    queue_ids = tuple(qid for qid, _ in queues)
    selected_queue_ids = set(queue_ids)

    # Build state mappings to upsert
    state_mappings = {}
    for sid, (sname, stype) in state_info.items():
        if not sname:
            continue
        status = status_for_external_state(sname)
        state_mappings[sid] = {
            "external_state_id": sid,
            "external_name": clean(sname, 250),
            "external_type": clean(stype, 120),
            "business_status": status,
            "is_configured": status != OTRSStateMapping.BusinessStatus.UNKNOWN,
            "source_last_seen_at": now,
        }

    # Extract lifecycle events and Ticket-CI relations for fetched tickets
    events = extract_lifecycle_events_api(histories_by_tid, queue_names_by_id, state_info)
    service.progress(f"[OTRS API] Eventos oficiais extraídos: {len(events)}.")

    support_ids = {ev["ticket_external_id"] for ev in events if ev["queue_name"] in NOC_QUEUE_NAMES}
    fetched_tids = [_number(tk.get("TicketID")) for tk in fetched_tickets if _number(tk.get("TicketID")) is not None]
    if fetched_tids:
        support_ids.update(
            OTRSTicket.objects.filter(external_id__in=fetched_tids, has_support_history=True)
            .values_list("external_id", flat=True)
        )

    # Normalize fetched tickets
    normalized_tickets = []
    warnings = []
    status_counts = Counter()
    relation_rows = []
    terminal_stats = {"closing_code_filled": 0, "responsibility_filled": 0, "resolved_at_filled": 0, "terminal_at_filled": 0}

    for tk in fetched_tickets:
        tid = _number(tk.get("TicketID"))
        tn = clean(tk.get("TicketNumber"), 80)
        if tid is None or not tn:
            raise ValueError("Snapshot de ticket API contém identificador ou número vazio.")
        qid = _number(tk.get("QueueID")) or 0
        qname = clean(tk.get("Queue"), 250) or queue_names_by_id.get(qid, "")
        if not qname:
            raise ValueError(f"Fila OTRS atual sem nome resolvido para ticket {tid}.")
        sid = _number(tk.get("StateID")) or 0
        sname = clean(tk.get("State"), 250) or (state_info.get(sid) or ("", ""))[0]
        stype = clean(tk.get("StateType"), 120) or (state_info.get(sid) or ("", ""))[1]
        bstatus = status_for_external_state(sname)
        if bstatus == OTRSStateMapping.BusinessStatus.UNKNOWN:
            warnings.append(f"Estado sem mapeamento explícito: {sname or sid}")
        status_counts[bstatus] += 1

        dfs = _dynamic_field_map(tk)
        closing_code_raw = clean(_df_scalar(dfs, "CodigoFechamento"), 250)
        resolved_at = source_datetime(_df_scalar(dfs, "ticketResolvido"))
        responsibility_raw = clean(_df_scalar(dfs, "RvalidacaoProcedenteImprocedente"), 120)
        responsibility_normalized = normalize_responsibility(responsibility_raw)

        # Terminal state timestamp from latest matching StateUpdate event (exact SQL parity)
        terminal_state_at = None
        canceled_at = None
        if bstatus in {OTRSStateMapping.BusinessStatus.RESOLVED, OTRSStateMapping.BusinessStatus.CANCELED}:
            matching_times = [
                source_datetime(ev.get("CreateTime"))
                for ev in histories_by_tid.get(tid, ())
                if str(ev.get("HistoryType") or "") == "StateUpdate" and _number(ev.get("StateID")) == sid
            ]
            matching_times = [dt for dt in matching_times if dt is not None]
            if matching_times:
                terminal_state_at = max(matching_times)
            else:
                terminal_state_at = source_datetime(tk.get("Closed"))
            if bstatus == OTRSStateMapping.BusinessStatus.CANCELED:
                canceled_at = terminal_state_at

        if closing_code_raw:
            terminal_stats["closing_code_filled"] += 1
        if responsibility_raw:
            terminal_stats["responsibility_filled"] += 1
        if resolved_at is not None:
            terminal_stats["resolved_at_filled"] += 1
        if terminal_state_at is not None:
            terminal_stats["terminal_at_filled"] += 1

        normalized_tickets.append({
            "external_id": tid,
            "ticket_number": tn,
            "title": clean(tk.get("Title"), 500),
            "queue_external_id": qid,
            "queue_name": qname,
            "external_state_id": sid,
            "external_state_name": sname,
            "external_state_type": stype,
            "business_status": bstatus,
            "is_business_open": bstatus in OPEN_STATUSES,
            "external_priority_id": _number(tk.get("PriorityID")),
            "priority_name": clean(tk.get("Priority"), 160),
            "external_type_id": _number(tk.get("TypeID")),
            "type_name": clean(tk.get("Type"), 160),
            "external_service_id": _number(tk.get("ServiceID")),
            "service_name": clean(tk.get("Service"), 250),
            "external_sla_id": _number(tk.get("SLAID")),
            "sla_name": clean(tk.get("SLA"), 250),
            "responsible_user_id": _number(tk.get("ResponsibleID")),
            "customer_id": clean(tk.get("CustomerID"), 250),
            "timeout": _number(tk.get("UnlockTimeout")),
            "until_time": _number(tk.get("UntilTime")),
            "escalation_time": _number(tk.get("EscalationTime")),
            "escalation_update_time": _number(tk.get("EscalationUpdateTime")),
            "escalation_response_time": _number(tk.get("EscalationResponseTime")),
            "escalation_solution_time": _number(tk.get("EscalationSolutionTime")),
            "source_created_at": source_datetime(tk.get("Created")),
            "source_changed_at": source_datetime(tk.get("Changed")),
            "closing_code_raw": closing_code_raw,
            "responsibility_raw": responsibility_raw,
            "responsibility_normalized": responsibility_normalized,
            "resolved_at": resolved_at,
            "terminal_state_at": terminal_state_at,
            "canceled_at": canceled_at,
            "has_support_history": qname in NOC_QUEUE_NAMES or tid in support_ids,
            "is_present_in_queue": qname in requested_set,
        })
        relation_rows.extend(extract_ticket_ci_relations(tk, histories_by_tid.get(tid, ())))

    # Validate exact TN uniqueness before mutating local mirror
    tn_counts = Counter(row["ticket_number"] for row in normalized_tickets)
    if any(count > 1 for count in tn_counts.values()):
        raise ValueError("Números de ticket duplicados; reconciliação cancelada.")
    if normalized_tickets:
        number_owners = {
            ticket.ticket_number: ticket.external_id
            for ticket in OTRSTicket.objects.filter(ticket_number__in=[row["ticket_number"] for row in normalized_tickets])
        }
        if any(number_owners.get(row["ticket_number"], row["external_id"]) != row["external_id"] for row in normalized_tickets):
            raise ValueError("TN já pertence a outro ID externo local; reconciliação cancelada.")

    unique_relation_rows = service._deduplicate_relation_rows(relation_rows)
    affected_ticket_ids = {item["external_id"] for item in normalized_tickets}
    stale_not_fetched = sorted(disappeared_ids - affected_ticket_ids)

    with transaction.atomic() if apply else _NullContext():
        mapping_counts = service._upsert_dimension(OTRSStateMapping, state_mappings, apply=apply)
        ticket_counts_summary = service._upsert_tickets(
            normalized_tickets, now=now, apply=apply, reconcile=False,
        )
        # In FULL mode, touch source_last_seen_at for confirmed-unchanged tickets and mark purged disappeared IDs stale
        if not is_incremental and ticket_ids is None:
            if apply and untouched_present_ids:
                untouched_list = sorted(untouched_present_ids)
                for offset in range(0, len(untouched_list), 500):
                    OTRSTicket.objects.filter(external_id__in=untouched_list[offset:offset + 500]).update(
                        source_last_seen_at=now,
                        source_synced_at=now,
                    )
            if apply and stale_not_fetched:
                OTRSTicket.objects.filter(external_id__in=stale_not_fetched, is_present_in_queue=True).update(
                    is_present_in_queue=False,
                    source_synced_at=now,
                )
            ticket_counts_summary["found"] = len(remote_queue_by_tid)
            ticket_counts_summary["processed"] = len(remote_queue_by_tid)
            ticket_counts_summary["unchanged"] += len(untouched_present_ids)
            ticket_counts_summary["stale"] += len(stale_not_fetched) + sum(
                1 for row in normalized_tickets if not row["is_present_in_queue"] and row["external_id"] in disappeared_ids
            )

        if apply:
            ticket_map = {
                row.external_id: row
                for row in OTRSTicket.objects.filter(external_id__in=list(affected_ticket_ids))
            }
            upsert_api_events_idempotent(events, ticket_map)
        else:
            existing_tickets = {
                row.external_id: row
                for row in OTRSTicket.objects.filter(external_id__in=list(affected_ticket_ids))
            }
            ticket_map = {
                item["external_id"]: existing_tickets.get(item["external_id"])
                or OTRSTicket(external_id=item["external_id"], **{k: v for k, v in item.items() if k != "external_id"})
                for item in normalized_tickets
            }

        relation_counts_summary = service._upsert_relations(
            unique_relation_rows,
            ticket_map=ticket_map,
            now=now,
            apply=apply,
            affected_ticket_ids=sorted(affected_ticket_ids) if affected_ticket_ids else [],
        )
        if apply:
            from .operational_identity import OperationalIdentityService
            affected_link_ids = list(
                OTRSTicketConfigItem.objects.filter(
                    ticket__external_id__in=affected_ticket_ids,
                    cmdb_link_id__isnull=False,
                ).values_list("cmdb_link_id", flat=True).distinct()
            ) if affected_ticket_ids else []
            if affected_link_ids:
                OperationalIdentityService.reconcile_all(apply=True, link_ids=affected_link_ids)
            from .otrs_snapshots import capture_hourly_backlog_checkpoint
            if ticket_ids is None and set(requested_queue_names) == set(COCKPIT_QUEUE_NAMES):
                capture_hourly_backlog_checkpoint(captured_at=now)

    # Build summary stats matching FULL/FAST output contract
    if not is_incremental and ticket_ids is None:
        queue_ticket_summary = [
            {"name": qname, "id": qid, "tickets": len(remote_ids_by_queue.get(qname, ()))}
            for qid, qname in queues
        ]
        # Full snapshot status distribution from local DB when FULL ran
        if apply:
            db_statuses = {
                row["business_status"]: row["total"]
                for row in OTRSTicket.objects.filter(is_present_in_queue=True, queue_name__in=requested_queue_names)
                .values("business_status").annotate(total=Count("id"))
            }
            status_counts = Counter(db_statuses)
            relation_counts_summary["found"] = OTRSTicketConfigItem.objects.filter(
                ticket__is_present_in_queue=True, ticket__queue_name__in=requested_queue_names, is_present_in_source=True,
            ).count()
        elif untouched_present_ids:
            # In dry-run FULL, add untouched mirrored tickets to status_counts for accurate reporting
            untouched_statuses = {
                row["business_status"]: row["total"]
                for row in OTRSTicket.objects.filter(
                    is_present_in_queue=True, queue_name__in=requested_queue_names,
                ).exclude(external_id__in=affected_ticket_ids)
                .values("business_status").annotate(total=Count("id"))
            }
            for st_key, cnt in untouched_statuses.items():
                status_counts[st_key] += cnt
    else:
        q_cnt = Counter(row["queue_name"] for row in normalized_tickets)
        queue_ticket_summary = [
            {"name": qname, "id": qid, "tickets": q_cnt.get(qname, 0)}
            for qid, qname in queues
        ]

    ticket_ci_counts = Counter(row["ticket_id"] for row in unique_relation_rows)
    ci_ticket_counts = Counter(normalized_name(row["config_item_id"]) for row in unique_relation_rows)
    relation_ci_ids = {row["config_item_id"] for row in unique_relation_rows}
    local_ci_ids = set(
        CMDBLinkMirror.objects.filter(source_config_item_id__in=relation_ci_ids)
        .values_list("source_config_item_id", flat=True)
    ) if relation_ci_ids else set()
    canonical_local_ci_ids = {normalized_name(cid) for cid in local_ci_ids}
    relation_stats = {
        "tickets_with_ci": len(ticket_ci_counts),
        "tickets_without_ci": max(0, len(normalized_tickets) - len(ticket_ci_counts)),
        "tickets_one_ci": sum(1 for count in ticket_ci_counts.values() if count == 1),
        "tickets_multiple_ci": sum(1 for count in ticket_ci_counts.values() if count > 1),
        "unique_config_items": len(ci_ticket_counts),
        "configitems_multiple_tickets": sum(1 for count in ci_ticket_counts.values() if count > 1),
        "resolved_local_links": sum(1 for row in unique_relation_rows if normalized_name(row["config_item_id"]) in canonical_local_ci_ids),
        "unresolved_local_links": sum(1 for row in unique_relation_rows if normalized_name(row["config_item_id"]) not in canonical_local_ci_ids),
    }

    final_statuses = {key: status_counts.get(key, 0) for key in OTRSStateMapping.BusinessStatus.values}
    http_reqs = getattr(service.client, "requests_count", requests_before) - requests_before
    cursor = max(
        now,
        max((item["source_changed_at"] for item in normalized_tickets if item.get("source_changed_at")), default=now),
    )
    return {
        "status": "APPLIED" if apply else "DRY_RUN",
        "source_mode": "serviceup_api",
        "queue": {"name": queues[0][1], "id": queues[0][0]},
        "queues": [{"name": qname, "id": qid} for qid, qname in queues],
        "tickets_by_queue": queue_ticket_summary,
        "tickets": ticket_counts_summary,
        "relations": relation_counts_summary,
        "state_mappings": mapping_counts,
        "ticket_terminal_fields": terminal_stats,
        "lifecycle_events": len(events),
        "relation_stats": relation_stats,
        "business_status": final_statuses,
        "business_open": sum(final_statuses[key] for key in OPEN_STATUSES),
        "cursor": cursor,
        "warnings": sorted(set(warnings)),
        "performance": {
            "duration_ms": int((time.perf_counter() - started) * 1000),
            "select_queries": http_reqs,
            "http_requests": http_reqs,
            "ticket_query_rows": len(normalized_tickets),
            "relation_rows": len(unique_relation_rows),
            "relation_batches": (len(normalized_tickets) + max(1, getattr(service.client, "otrs_batch_size", 50)) - 1) // max(1, getattr(service.client, "otrs_batch_size", 50)) if normalized_tickets else 0,
        },
    }
