"""Unified read-only client for the ServiceUp / OTRS GenericInterface API.

Serves both CMDB (ConfigItemSearch / ConfigItemGet) and OTRS Ticket operations
(SessionCreate, TicketSearch, TicketGet, TicketHistoryGet) over HTTPS with a
single connection configuration, centralized session auth, shared concurrency
and rate control, exponential backoff on transient failures / HTTP 429,
sanitized logs, and latency/volume metrics.
"""
from __future__ import annotations

from collections import Counter
from contextlib import contextmanager
from datetime import datetime
import http.client
import json
import logging
import random
import re
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from urllib.parse import quote_plus, urljoin, urlsplit

from django.utils import timezone

from aplicativos.integracoes.otrs_queues import COCKPIT_QUEUE_NAMES
from aplicativos.integracoes.services.errors import (
    CMDBAuthenticationError,
    CMDBInvalidResponseError,
    CMDBTimeoutError,
    CMDBTLSFailure,
    CMDBUnavailableError,
    IntegrationNotConfigured,
    OTRSAuthenticationError,
    OTRSInvalidResponseError,
    OTRSPermissionError,
    OTRSRateLimitError,
    OTRSTimeoutError,
    OTRSTLSCertificateError,
    OTRSUnavailableError,
)

logger = logging.getLogger(__name__)

# Process-wide concurrency and pacing guard shared by CMDB and OTRS sync jobs.
_SHARED_SEMAPHORE = threading.BoundedSemaphore(3)
_PACE_LOCK = threading.Lock()
_LAST_REQUEST_MONOTONIC = 0.0


def _otrs_naive_local_string(value) -> str:
    """Format a datetime or string as OTRS local naive 'YYYY-MM-DD HH:MM:SS'."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, datetime):
        if timezone.is_aware(value):
            value = timezone.localtime(value, timezone.get_default_timezone())
        return value.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
    return str(value).strip()


class ServiceUpClient:
    """Unified read-only GenericInterface client for ServiceUp CMDB and OTRS."""

    # Confirmed ServiceUp GenericInterface endpoints
    SEARCH_PATH = "CMDB/ConfigItemSearch"
    GET_PATH = "CMDB/ConfigItemGet"
    SESSION_PATH = "GenericTicketConnectorREST/Session"
    TICKET_SEARCH_PATH = "GenericTicketConnectorREST/TicketSearch"
    TICKET_GET_PREFIX = "GenericTicketConnectorREST/Ticket"
    TICKET_HISTORY_PREFIX = "GenericTicketConnectorREST/TicketHistory"

    MAX_LIMIT = 100
    MAX_STUDY_LIMIT = 5000
    MAX_TICKET_BATCH = 100
    MAX_HISTORY_BATCH = 50
    MAX_RESPONSE_BYTES = 16 * 1024 * 1024
    CMDB_MAX_RESPONSE_BYTES = 8 * 1024 * 1024

    PUBLIC_ITEM_FIELDS = (
        "ConfigItemID", "Number", "Name", "Class", "CurDeplState",
        "CurDeplStateType", "CurInciState", "CurInciStateType", "VersionID", "LastVersionID", "CIXMLData",
    )
    SENSITIVE_PARTS = (
        "password", "passwd", "pwd", "senha", "credential", "secret", "token",
        "auth", "cookie", "session", "apikey", "privatekey", "portalusername", "usuarioportal",
    )

    AVAILABLE_OPERATIONS = {
        "cmdb": ("CMDB/ConfigItemSearch", "CMDB/ConfigItemGet"),
        "otrs": (
            "GenericTicketConnectorREST/Session",
            "GenericTicketConnectorREST/TicketSearch",
            "GenericTicketConnectorREST/Ticket/:TicketID",
            "GenericTicketConnectorREST/TicketHistory/:TicketID",
        ),
    }

    def __init__(
        self,
        *,
        base_url,
        username,
        password,
        timeout=20,
        verify_tls=True,
        batch_size=50,
        otrs_batch_size=50,
        otrs_history_batch_size=30,
        max_retries=2,
        min_interval_ms=None,
        opener=None,
        sleep_func=None,
    ):
        parsed = urlsplit((base_url or "").strip())
        if (
            parsed.scheme.casefold() != "https"
            or not parsed.netloc
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise IntegrationNotConfigured()
        if not username or not password:
            raise IntegrationNotConfigured()
        self.base_url = base_url.rstrip("/")
        self._base_includes_webservice = urlsplit(self.base_url).path.rstrip("/").casefold().endswith("/webservice")
        self.username = username
        self.password = password
        self.timeout = max(1, min(int(timeout or 20), 60))
        self.verify_tls = bool(verify_tls)
        self.batch_size = max(1, min(int(batch_size or 50), 100))
        self.otrs_batch_size = max(1, min(int(otrs_batch_size or 50), self.MAX_TICKET_BATCH))
        self.otrs_history_batch_size = max(1, min(int(otrs_history_batch_size or 30), self.MAX_HISTORY_BATCH))
        self.max_retries = max(0, min(int(max_retries if max_retries is not None else 2), 5))
        # Disable pacing automatically when a mock opener is injected in unit tests.
        self.min_interval_ms = (
            0 if opener is not None and min_interval_ms is None
            else max(0, min(int(20 if min_interval_ms is None else min_interval_ms), 2000))
        )
        self._sleep = sleep_func or time.sleep

        if opener is None:
            if self.verify_tls:
                context = ssl.create_default_context()
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))
            else:
                opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
        self.opener = opener

        self._session_id = ""
        self._session_lock = threading.Lock()
        self.requests_count = 0
        self.select_queries_count = 0  # Compat alias for callers reporting query metrics
        self._metrics = {
            "requests": 0,
            "cmdb_requests": 0,
            "otrs_requests": 0,
            "session_requests": 0,
            "retries": 0,
            "failures": 0,
            "rate_limited": 0,
            "total_latency_ms": 0,
            "max_latency_ms": 0,
            "bytes_received": 0,
            "operations": Counter(),
        }

    @property
    def metrics(self) -> dict:
        reqs = self._metrics["requests"]
        return {
            "requests": reqs,
            "cmdb_requests": self._metrics["cmdb_requests"],
            "otrs_requests": self._metrics["otrs_requests"],
            "session_requests": self._metrics["session_requests"],
            "retries": self._metrics["retries"],
            "failures": self._metrics["failures"],
            "rate_limited": self._metrics["rate_limited"],
            "total_latency_ms": self._metrics["total_latency_ms"],
            "avg_latency_ms": round(self._metrics["total_latency_ms"] / reqs, 1) if reqs else 0.0,
            "max_latency_ms": self._metrics["max_latency_ms"],
            "bytes_received": self._metrics["bytes_received"],
            "operations": dict(self._metrics["operations"]),
        }

    @contextmanager
    def read_only_session(self):
        """Session scope for multi-step read-only OTRS API operations."""
        yield self

    @contextmanager
    def read_only_snapshot(self):
        """Compatibility context manager for multi-batch read-only API reads."""
        yield self

    # =========================================================================
    # Low-level HTTP transport, session auth, concurrency & backoff
    # =========================================================================

    def _endpoint_url(self, endpoint: str, query: dict | None = None) -> str:
        endpoint_prefix = "" if self._base_includes_webservice else "Webservice/"
        url = urljoin(self.base_url.rstrip("/") + "/", endpoint_prefix + endpoint.lstrip("/"))
        if query:
            parts = []
            for key, value in query.items():
                if value is None:
                    continue
                if isinstance(value, (list, tuple)):
                    for item in value:
                        parts.append(f"{quote_plus(str(key))}={quote_plus(str(item))}")
                else:
                    parts.append(f"{quote_plus(str(key))}={quote_plus(str(value))}")
            if parts:
                url = f"{url}?{'&'.join(parts)}"
        return url

    def _pace(self):
        global _LAST_REQUEST_MONOTONIC
        if self.min_interval_ms <= 0:
            return
        min_gap = self.min_interval_ms / 1000.0
        with _PACE_LOCK:
            now = time.monotonic()
            wait = (_LAST_REQUEST_MONOTONIC + min_gap) - now
            if wait > 0:
                self._sleep(wait)
                now = time.monotonic()
            _LAST_REQUEST_MONOTONIC = now

    def _backoff_delay(self, attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                parsed = float(str(retry_after).strip())
                if 0 < parsed <= 30:
                    return parsed
            except (TypeError, ValueError):
                pass
        base = min(16.0, 0.5 * (2 ** attempt))
        return base + random.uniform(0.0, 0.25)

    def _map_domain_error(self, domain: str, kind: str, *, http_status=None, error_code="", technical_detail=""):
        if domain == "cmdb":
            mapping = {
                "auth": CMDBAuthenticationError,
                "permission": CMDBAuthenticationError,
                "timeout": CMDBTimeoutError,
                "tls": CMDBTLSFailure,
                "invalid": CMDBInvalidResponseError,
                "rate_limit": CMDBUnavailableError,
                "unavailable": CMDBUnavailableError,
            }
        else:
            mapping = {
                "auth": OTRSAuthenticationError,
                "permission": OTRSPermissionError,
                "timeout": OTRSTimeoutError,
                "tls": OTRSTLSCertificateError,
                "invalid": OTRSInvalidResponseError,
                "rate_limit": OTRSRateLimitError,
                "unavailable": OTRSUnavailableError,
            }
        exc_cls = mapping[kind]
        return exc_cls(http_status=http_status, error_code=error_code, technical_detail=technical_detail)

    def _request_json(
        self,
        *,
        method: str,
        endpoint: str,
        domain: str,
        operation_name: str,
        payload: dict | None = None,
        query: dict | None = None,
        max_bytes: int | None = None,
    ):
        url = self._endpoint_url(endpoint, query=query)
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        limit_bytes = max_bytes or self.MAX_RESPONSE_BYTES

        last_exc = None
        for attempt in range(self.max_retries + 1):
            request = urllib.request.Request(url, data=body, headers=headers, method=method)
            self._pace()
            started = time.perf_counter()
            self.requests_count += 1
            self.select_queries_count += 1
            self._metrics["requests"] += 1
            if domain == "cmdb":
                self._metrics["cmdb_requests"] += 1
            elif operation_name == "SessionCreate":
                self._metrics["session_requests"] += 1
            else:
                self._metrics["otrs_requests"] += 1
            self._metrics["operations"][operation_name] += 1

            try:
                with _SHARED_SEMAPHORE:
                    with self.opener.open(request, timeout=self.timeout) as response:
                        raw = response.read(limit_bytes + 1)
                elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
                self._metrics["total_latency_ms"] += elapsed_ms
                self._metrics["max_latency_ms"] = max(self._metrics["max_latency_ms"], elapsed_ms)
                self._metrics["bytes_received"] += len(raw)
                if len(raw) > limit_bytes:
                    self._metrics["failures"] += 1
                    raise self._map_domain_error(domain, "invalid", error_code="response_too_large")
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, (dict, list)):
                    self._metrics["failures"] += 1
                    raise self._map_domain_error(domain, "invalid", error_code="unexpected_json_root")
                self._raise_if_api_error(parsed, domain=domain)
                return parsed
            except urllib.error.HTTPError as exc:
                elapsed_ms = max(0, int((time.perf_counter() - started) * 1000))
                self._metrics["total_latency_ms"] += elapsed_ms
                code = exc.code
                if code == 429:
                    self._metrics["rate_limited"] += 1
                    retry_after = exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None
                    if attempt < self.max_retries:
                        self._metrics["retries"] += 1
                        logger.warning(
                            "ServiceUp HTTP 429 operation=%s attempt=%s/%s",
                            operation_name, attempt + 1, self.max_retries + 1,
                        )
                        self._sleep(self._backoff_delay(attempt, retry_after))
                        continue
                    self._metrics["failures"] += 1
                    raise self._map_domain_error(domain, "rate_limit", http_status=429, error_code="http_429") from None
                if code in (502, 503, 504) and attempt < self.max_retries:
                    self._metrics["retries"] += 1
                    logger.warning(
                        "ServiceUp transient HTTP %s operation=%s attempt=%s/%s",
                        code, operation_name, attempt + 1, self.max_retries + 1,
                    )
                    self._sleep(self._backoff_delay(attempt))
                    continue
                self._metrics["failures"] += 1
                if code == 401:
                    raise self._map_domain_error(domain, "auth", http_status=code, error_code="http_401") from None
                if code == 403:
                    raise self._map_domain_error(domain, "permission", http_status=code, error_code="http_403") from None
                if code == 404:
                    raise self._map_domain_error(domain, "invalid", http_status=404, error_code="http_404") from None
                if code in (400, 422):
                    raise self._map_domain_error(domain, "invalid", http_status=code, error_code=f"http_{code}") from None
                raise self._map_domain_error(domain, "unavailable", http_status=code, error_code=f"http_{code}") from None
            except (TimeoutError, socket.timeout):
                if attempt < self.max_retries:
                    self._metrics["retries"] += 1
                    logger.warning(
                        "ServiceUp timeout operation=%s attempt=%s/%s",
                        operation_name, attempt + 1, self.max_retries + 1,
                    )
                    self._sleep(self._backoff_delay(attempt))
                    continue
                self._metrics["failures"] += 1
                raise self._map_domain_error(domain, "timeout", error_code="timeout") from None
            except http.client.HTTPException:
                if attempt < self.max_retries:
                    self._metrics["retries"] += 1
                    self._sleep(self._backoff_delay(attempt))
                    continue
                self._metrics["failures"] += 1
                raise self._map_domain_error(domain, "unavailable", error_code="http_protocol_error") from None
            except urllib.error.URLError as exc:
                reason = getattr(exc, "reason", None)
                if isinstance(reason, ssl.SSLCertVerificationError):
                    self._metrics["failures"] += 1
                    raise self._map_domain_error(domain, "tls", error_code="tls_verify_failed") from None
                if isinstance(reason, ssl.SSLError):
                    self._metrics["failures"] += 1
                    raise self._map_domain_error(domain, "tls", error_code="tls_error") from None
                if isinstance(reason, (TimeoutError, socket.timeout)):
                    if attempt < self.max_retries:
                        self._metrics["retries"] += 1
                        self._sleep(self._backoff_delay(attempt))
                        continue
                    self._metrics["failures"] += 1
                    raise self._map_domain_error(domain, "timeout", error_code="timeout") from None
                if attempt < self.max_retries:
                    self._metrics["retries"] += 1
                    self._sleep(self._backoff_delay(attempt))
                    continue
                self._metrics["failures"] += 1
                raise self._map_domain_error(domain, "unavailable", error_code="url_error") from None
            except (UnicodeError, json.JSONDecodeError, ValueError):
                self._metrics["failures"] += 1
                raise self._map_domain_error(domain, "invalid", error_code="invalid_json") from None
            except (CMDBAuthenticationError, CMDBInvalidResponseError, OTRSAuthenticationError, OTRSPermissionError, OTRSInvalidResponseError):
                self._metrics["failures"] += 1
                raise
            except Exception as exc:
                last_exc = exc
                self._metrics["failures"] += 1
                raise self._map_domain_error(domain, "unavailable", error_code=type(exc).__name__) from None
        if last_exc:
            raise self._map_domain_error(domain, "unavailable") from None

    def ensure_session(self, *, force_refresh: bool = False) -> str:
        """Obtain or reuse a ServiceUp GenericInterface SessionID."""
        with self._session_lock:
            if self._session_id and not force_refresh:
                return self._session_id
            response = self._request_json(
                method="POST",
                endpoint=self.SESSION_PATH,
                domain="otrs",
                operation_name="SessionCreate",
                payload={"UserLogin": self.username, "Password": self.password},
            )
            session_id = str(response.get("SessionID") or "").strip() if isinstance(response, dict) else ""
            if not session_id:
                raise OTRSAuthenticationError(error_code="session_missing", http_status=200)
            self._session_id = session_id
            return self._session_id

    def invalidate_session(self):
        with self._session_lock:
            self._session_id = ""

    def _otrs_request(self, *, method: str, endpoint: str, operation_name: str, payload: dict | None = None, query: dict | None = None):
        """Execute an OTRS GenericInterface call using SessionID with single session-renewal retry."""
        for attempt in range(2):
            session_id = self.ensure_session(force_refresh=(attempt > 0))
            call_payload = None
            call_query = None
            if payload is not None:
                call_payload = {**payload, "SessionID": session_id}
            else:
                call_query = {**(query or {}), "SessionID": session_id}
            try:
                return self._request_json(
                    method=method,
                    endpoint=endpoint,
                    domain="otrs",
                    operation_name=operation_name,
                    payload=call_payload,
                    query=call_query,
                )
            except OTRSAuthenticationError:
                # Retry once with a fresh SessionID in case the cached session expired.
                if attempt == 0 and self._session_id:
                    self.invalidate_session()
                    continue
                raise

    # =========================================================================
    # CMDB Operations (100% backward compatible with CMDBClient)
    # =========================================================================

    def _post(self, endpoint, payload):
        """POST to CMDB endpoint with JSON body auth (preserves CMDBClient contract)."""
        authenticated_payload = {**payload, "UserLogin": self.username, "Password": self.password}
        op_name = endpoint.rsplit("/", 1)[-1] or "CMDBPost"
        return self._request_json(
            method="POST",
            endpoint=endpoint,
            domain="cmdb",
            operation_name=op_name,
            payload=authenticated_payload,
            max_bytes=self.CMDB_MAX_RESPONSE_BYTES,
        )

    def test_connection(self):
        return self.test_cmdb_connection()

    def test_cmdb_connection(self):
        response = self._post(self.SEARCH_PATH, {"ConfigItem": {"Class": "Links de internet", "Limit": 1}})
        if not self._contains_item_ids(response):
            raise CMDBInvalidResponseError()
        return True

    def search_items(self, *, class_name="", number="", name="", cixml_data="", limit=25):
        limit = max(1, min(int(limit), self.MAX_LIMIT))
        filters = {"Class": class_name, "Number": number, "Name": name}
        config_item = {key: str(value).strip() for key, value in filters.items() if str(value or "").strip()}
        if str(cixml_data or "").strip():
            try:
                parsed_xml_filter = json.loads(cixml_data)
                config_item["CIXMLData"] = parsed_xml_filter if isinstance(parsed_xml_filter, dict) else cixml_data.strip()
            except (TypeError, json.JSONDecodeError):
                config_item["CIXMLData"] = cixml_data.strip()
        config_item["Limit"] = limit
        response = self._post(self.SEARCH_PATH, {"ConfigItem": config_item})
        items = self._items_from_response(response)
        if items:
            return items[:limit]
        identifiers = self._item_ids_from_response(response)
        return self.get_items(identifiers[:limit]) if identifiers else []

    def search_item_ids(self, *, class_name="", limit=100):
        config_item = {"Class": str(class_name).strip()}
        if limit is not None:
            config_item["Limit"] = max(1, min(int(limit), self.MAX_STUDY_LIMIT))
        response = self._post(self.SEARCH_PATH, {"ConfigItem": config_item})
        if not self._contains_item_ids(response):
            raise CMDBInvalidResponseError()
        return self._item_ids_from_response(response)

    def get_items(self, config_item_ids):
        identifiers = []
        for value in config_item_ids:
            item = str(value).strip()
            if item and item not in identifiers:
                identifiers.append(item)
        if not identifiers:
            return []
        results = []
        for offset in range(0, len(identifiers), self.batch_size):
            batch = identifiers[offset:offset + self.batch_size]
            response = self._post(self.GET_PATH, {"ConfigItemID": ",".join(batch)})
            results.extend(self._items_from_response(response))
        return results

    # =========================================================================
    # OTRS GenericInterface Read-Only Operations
    # =========================================================================

    def test_otrs_connection(self) -> dict:
        """Test SessionCreate, TicketSearch, TicketGet, and TicketHistoryGet read-only."""
        started = time.perf_counter()
        self.ensure_session(force_refresh=True)
        ids = self.ticket_search({"Queues": list(COCKPIT_QUEUE_NAMES), "Limit": 1})
        ticket_ok = False
        history_ok = False
        sample_id = None
        if ids:
            sample_id = ids[0]
            tickets = self.ticket_get([sample_id], dynamic_fields=True, all_articles=False, extended=True)
            ticket_ok = bool(tickets and int(tickets[0].get("TicketID") or 0) == sample_id)
            histories = self.ticket_history_get([sample_id])
            history_ok = sample_id in histories and isinstance(histories[sample_id], list)
        else:
            # Empty monitored queues are valid if search returned a valid empty response
            ticket_ok = True
            history_ok = True
        if not ticket_ok or not history_ok:
            raise OTRSInvalidResponseError(error_code="otrs_capability_check_failed")
        return {
            "ok": True,
            "session_ok": True,
            "ticket_search_ok": True,
            "ticket_get_ok": ticket_ok,
            "ticket_history_ok": history_ok,
            "sample_ticket_id": sample_id,
            "operations": list(self.AVAILABLE_OPERATIONS["otrs"]),
            "latency_ms": max(0, int((time.perf_counter() - started) * 1000)),
        }

    def ticket_search(self, filters: dict) -> list[int]:
        """Run GenericTicketConnectorREST/TicketSearch and return unique int TicketIDs."""
        payload = {key: value for key, value in (filters or {}).items() if value is not None}
        response = self._otrs_request(
            method="POST",
            endpoint=self.TICKET_SEARCH_PATH,
            operation_name="TicketSearch",
            payload=payload,
        )
        if not isinstance(response, dict):
            raise OTRSInvalidResponseError(error_code="ticket_search_invalid")
        raw_ids = response.get("TicketID")
        if raw_ids in (None, "", []):
            return []
        if not isinstance(raw_ids, list):
            raw_ids = [raw_ids]
        result = []
        seen = set()
        for value in raw_ids:
            try:
                tid = int(str(value).strip())
            except (TypeError, ValueError):
                continue
            if tid > 0 and tid not in seen:
                seen.add(tid)
                result.append(tid)
        return result

    def ticket_get(
        self,
        ticket_ids,
        *,
        dynamic_fields: bool = True,
        all_articles: bool = False,
        extended: bool = True,
        batch_size: int | None = None,
    ) -> list[dict]:
        """Fetch tickets in comma-separated batches via GET Ticket/:TicketID."""
        ids = []
        seen = set()
        for value in ticket_ids or ():
            try:
                tid = int(value)
            except (TypeError, ValueError):
                continue
            if tid > 0 and tid not in seen:
                seen.add(tid)
                ids.append(tid)
        if not ids:
            return []
        step = max(1, min(int(batch_size or self.otrs_batch_size), self.MAX_TICKET_BATCH))
        results = []
        for offset in range(0, len(ids), step):
            batch = ids[offset:offset + step]
            endpoint = f"{self.TICKET_GET_PREFIX}/{','.join(str(x) for x in batch)}"
            query = {
                "DynamicFields": 1 if dynamic_fields else 0,
                "AllArticles": 1 if all_articles else 0,
                "Extended": 1 if extended else 0,
            }
            response = self._otrs_request(
                method="GET",
                endpoint=endpoint,
                operation_name="TicketGet",
                query=query,
            )
            tickets = response.get("Ticket") if isinstance(response, dict) else None
            if tickets is None:
                continue
            if isinstance(tickets, dict):
                tickets = [tickets]
            if not isinstance(tickets, list):
                raise OTRSInvalidResponseError(error_code="ticket_get_invalid")
            results.extend(item for item in tickets if isinstance(item, dict))
        return results

    def ticket_history_get(self, ticket_ids, *, batch_size: int | None = None) -> dict[int, list[dict]]:
        """Fetch ticket histories in comma-separated batches via GET TicketHistory/:TicketID."""
        ids = []
        seen = set()
        for value in ticket_ids or ():
            try:
                tid = int(value)
            except (TypeError, ValueError):
                continue
            if tid > 0 and tid not in seen:
                seen.add(tid)
                ids.append(tid)
        if not ids:
            return {}
        step = max(1, min(int(batch_size or self.otrs_history_batch_size), self.MAX_HISTORY_BATCH))
        histories: dict[int, list[dict]] = {}
        for offset in range(0, len(ids), step):
            batch = ids[offset:offset + step]
            endpoint = f"{self.TICKET_HISTORY_PREFIX}/{','.join(str(x) for x in batch)}"
            response = self._otrs_request(
                method="GET",
                endpoint=endpoint,
                operation_name="TicketHistoryGet",
                query={},
            )
            items = response.get("TicketHistory") if isinstance(response, dict) else None
            if items is None:
                continue
            if isinstance(items, dict):
                items = [items]
            if not isinstance(items, list):
                raise OTRSInvalidResponseError(error_code="ticket_history_invalid")
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                try:
                    tid = int(entry.get("TicketID") or 0)
                except (TypeError, ValueError):
                    continue
                if tid > 0:
                    raw_history = entry.get("History") or []
                    if isinstance(raw_history, dict):
                        raw_history = [raw_history]
                    histories[tid] = [row for row in raw_history if isinstance(row, dict)]
        return histories

    # =========================================================================
    # Consumer Read-Only Lookups (PBroker, Quality TQ, Relatórios)
    # =========================================================================

    def find_pbroker_tickets(self, *, rec_id, since, until, limit=25) -> list[dict]:
        """Bounded read-only API lookup for Claro PBroker solicitation tickets.

        Searches by exact creation time window combined with REC match in Title
        and Article Body, then fetches articles transiently (never persisted).
        """
        rec_clean = str(rec_id or "").strip()
        if not rec_clean or len(rec_clean) > 40 or not re.fullmatch(r"[A-Za-z0-9._-]+", rec_clean):
            raise OTRSInvalidResponseError(error_code="invalid_rec_id")
        if since is None or until is None:
            raise OTRSInvalidResponseError(error_code="invalid_time_window")
        limit = max(1, min(int(limit or 25), 50))
        since_str = _otrs_naive_local_string(since)
        until_str = _otrs_naive_local_string(until)

        base_window = {
            "TicketCreateTimeNewerDate": since_str,
            "TicketCreateTimeOlderDate": until_str,
            "Limit": limit,
        }
        candidate_ids = []
        seen = set()
        for extra in ({"Title": f"*{rec_clean}*"}, {"MIMEBase_Body": f"*{rec_clean}*"}):
            for tid in self.ticket_search({**base_window, **extra}):
                if tid not in seen:
                    seen.add(tid)
                    candidate_ids.append(tid)
                if len(candidate_ids) >= limit:
                    break
            if len(candidate_ids) >= limit:
                break

        if not candidate_ids:
            return []

        tickets = self.ticket_get(candidate_ids[:limit], dynamic_fields=False, all_articles=True, extended=False)
        rows = []
        for ticket in tickets:
            tid = int(ticket.get("TicketID") or 0)
            tn = str(ticket.get("TicketNumber") or "").strip()
            title = str(ticket.get("Title") or "").strip()
            queue_id = int(ticket.get("QueueID") or 0)
            queue_name = str(ticket.get("Queue") or "").strip()
            state_id = int(ticket.get("StateID") or 0)
            state_name = str(ticket.get("State") or "").strip()
            create_time = str(ticket.get("Created") or "").strip()
            articles = ticket.get("Article") or []
            if isinstance(articles, dict):
                articles = [articles]
            if not articles:
                rows.append({
                    "ticket_id": tid,
                    "ticket_number": tn,
                    "title": title,
                    "queue_id": queue_id,
                    "queue_name": queue_name,
                    "state_id": state_id,
                    "state_name": state_name,
                    "create_time": create_time,
                    "article_id": 0,
                    "article_subject": "",
                    "article_from": "",
                    "article_body": "",
                })
                continue
            for article in articles:
                if not isinstance(article, dict):
                    continue
                rows.append({
                    "ticket_id": tid,
                    "ticket_number": tn,
                    "title": title,
                    "queue_id": queue_id,
                    "queue_name": queue_name,
                    "state_id": state_id,
                    "state_name": state_name,
                    "create_time": create_time,
                    "article_id": int(article.get("ArticleID") or 0),
                    "article_subject": str(article.get("Subject") or "").strip(),
                    "article_from": str(article.get("From") or "").strip(),
                    "article_body": str(article.get("Body") or ""),
                })
        rows.sort(key=lambda item: (item["create_time"], item["article_id"]))
        return rows[:limit * 4]

    def fetch_quality_articles(self, queue_name, *, after_article_id=0, limit=100) -> list[dict]:
        """Read a bounded batch of articles for one Quality queue via GenericInterface."""
        queue_name = str(queue_name or "").strip()
        if not queue_name:
            raise OTRSInvalidResponseError(error_code="invalid_queue_name")
        try:
            after_article_id = max(0, int(after_article_id))
            limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            raise OTRSInvalidResponseError(error_code="invalid_pagination") from None

        ticket_ids = self.ticket_search({
            "Queues": [queue_name],
            "SortBy": "Changed",
            "OrderBy": "Down",
            "Limit": min(200, max(50, limit)),
        })
        if not ticket_ids:
            return []
        tickets = self.ticket_get(ticket_ids, dynamic_fields=False, all_articles=True, extended=False)
        rows = []
        for ticket in tickets:
            if str(ticket.get("Queue") or "").strip() != queue_name:
                continue
            tid = int(ticket.get("TicketID") or 0)
            tn = str(ticket.get("TicketNumber") or "").strip()
            qid = int(ticket.get("QueueID") or 0)
            qname = str(ticket.get("Queue") or "").strip()
            sid = int(ticket.get("StateID") or 0)
            sname = str(ticket.get("State") or "").strip()
            articles = ticket.get("Article") or []
            if isinstance(articles, dict):
                articles = [articles]
            for article in articles:
                if not isinstance(article, dict):
                    continue
                aid = int(article.get("ArticleID") or 0)
                if aid <= after_article_id:
                    continue
                rows.append({
                    "article_id": aid,
                    "ticket_id": tid,
                    "ticket_number": tn,
                    "queue_id": qid,
                    "queue_name": qname,
                    "state_id": sid,
                    "state_name": sname,
                    "article_body": str(article.get("Body") or ""),
                })
        rows.sort(key=lambda item: item["article_id"])
        return rows[:limit]

    def find_quality_ticket_article_by_qid(self, ticket_number, correlation_id, *, limit=20) -> list[dict]:
        """Bounded read-only reconciliation lookup by ticket number and exact body QID."""
        ticket_number = str(ticket_number or "").strip()
        correlation_id = str(correlation_id or "").strip().upper()
        if (
            not ticket_number
            or len(ticket_number) > 80
            or not re.fullmatch(r"ARION-QID-[0-9A-F]{32}", correlation_id)
        ):
            raise OTRSInvalidResponseError(error_code="invalid_qid_lookup")
        limit = max(1, min(int(limit or 20), 20))
        ticket_ids = self.ticket_search({"TicketNumber": ticket_number, "Limit": 5})
        if not ticket_ids:
            return []
        tickets = self.ticket_get(ticket_ids, dynamic_fields=False, all_articles=True, extended=False)
        rows = []
        for ticket in tickets:
            if str(ticket.get("TicketNumber") or "").strip() != ticket_number:
                continue
            tid = int(ticket.get("TicketID") or 0)
            qid = int(ticket.get("QueueID") or 0)
            qname = str(ticket.get("Queue") or "").strip()
            sid = int(ticket.get("StateID") or 0)
            sname = str(ticket.get("State") or "").strip()
            articles = ticket.get("Article") or []
            if isinstance(articles, dict):
                articles = [articles]
            for article in articles:
                if not isinstance(article, dict):
                    continue
                body = str(article.get("Body") or "")
                if correlation_id not in body.upper():
                    continue
                rows.append({
                    "article_id": int(article.get("ArticleID") or 0),
                    "article_time": str(article.get("CreateTime") or "").strip(),
                    "ticket_id": tid,
                    "ticket_number": ticket_number,
                    "queue_id": qid,
                    "queue_name": qname,
                    "state_id": sid,
                    "state_name": sname,
                    "article_body": body,
                })
        rows.sort(key=lambda item: item["article_id"])
        return rows[:limit]

    def fetch_quality_ticket_states(self, ticket_ids, *, queue_names, limit=200) -> list[dict]:
        """Refresh metadata for already linked Quality tickets without reading articles."""
        ids = tuple(dict.fromkeys(int(value) for value in ticket_ids if int(value) > 0))
        names = tuple(dict.fromkeys(str(value).strip() for value in queue_names if str(value).strip()))
        limit = max(1, min(int(limit or 200), 200))
        if not ids or not names:
            return []
        tickets = self.ticket_get(ids[:limit], dynamic_fields=False, all_articles=False, extended=False)
        return [
            {
                "ticket_id": int(ticket.get("TicketID") or 0),
                "ticket_number": str(ticket.get("TicketNumber") or "").strip(),
                "queue_id": int(ticket.get("QueueID") or 0),
                "queue_name": str(ticket.get("Queue") or "").strip(),
                "state_id": int(ticket.get("StateID") or 0),
                "state_name": str(ticket.get("State") or "").strip(),
            }
            for ticket in tickets
            if int(ticket.get("TicketID") or 0) > 0
        ]

    def lookup_general_tickets(self, specs, *, max_candidates=500, max_specs=100) -> tuple[list[dict], bool]:
        """Bounded metadata-only search for Claro Multas enrichment via GenericInterface."""
        all_specs = [dict(item) for item in (specs or ())]
        truncated = len(all_specs) > max_specs
        specs = all_specs[:max_specs]
        if not specs:
            return [], False

        exact_numbers = sorted({str(item.get("identifier") or "").strip() for item in specs if item.get("identifier")})
        prefixes = sorted({str(item.get("prefix") or "").strip() for item in specs if item.get("prefix")})
        lp_values = sorted({str(item.get("lp") or "").strip() for item in specs if item.get("lp")})

        candidate_ids = []
        seen = set()

        def collect(search_payload):
            nonlocal truncated
            remaining = max_candidates - len(candidate_ids)
            if remaining <= 0:
                truncated = True
                return
            found = self.ticket_search({**search_payload, "Limit": remaining + 1})
            if len(found) > remaining:
                truncated = True
            for tid in found[:remaining]:
                if tid not in seen:
                    seen.add(tid)
                    candidate_ids.append(tid)

        for number in exact_numbers:
            collect({"TicketNumber": number})
        for prefix in prefixes:
            collect({"TicketNumber": f"{prefix}*"})
        for lp in lp_values:
            collect({"Title": f"*{lp}*"})

        if not candidate_ids:
            return [], truncated

        tickets = self.ticket_get(candidate_ids, dynamic_fields=False, all_articles=False, extended=True)
        rows = []
        for ticket in tickets:
            resp_id = ticket.get("ResponsibleID")
            try:
                resp_id = int(resp_id) if resp_id not in (None, "") else None
            except (TypeError, ValueError):
                resp_id = None
            rows.append({
                "external_id": int(ticket.get("TicketID") or 0),
                "number": str(ticket.get("TicketNumber") or "").strip(),
                "title": str(ticket.get("Title") or "").strip(),
                "queue": str(ticket.get("Queue") or "").strip(),
                "state": str(ticket.get("State") or "").strip(),
                "responsible": resp_id,
                "created_at": str(ticket.get("Created") or "").strip() or None,
                "changed_at": str(ticket.get("Changed") or "").strip() or None,
                "closed_at": str(ticket.get("Closed") or "").strip() or None,
                "source": "OTRS_GENERAL",
            })
        return rows, truncated

    # =========================================================================
    # Response parsing & sanitization helpers (preserved from CMDBClient)
    # =========================================================================

    @classmethod
    def _items_from_response(cls, response):
        if isinstance(response, list):
            items = []
            for value in response:
                items.extend(cls._items_from_response(value))
            return items
        if not isinstance(response, dict):
            return []
        normalized = {cls._normalize_key(key): value for key, value in response.items()}
        if any(key in normalized for key in ("name", "number", "cixmldata", "curdeplstate", "curincistate", "versionid")):
            return [response]
        containers = {"configitem", "configitems", "items", "item", "result", "data", "configitemsearch", "configitemget"}
        if "configitemid" in normalized and not isinstance(normalized["configitemid"], (dict, list, tuple)) and not containers.intersection(normalized):
            return [response]
        for key, value in response.items():
            if cls._normalize_key(key) in containers:
                found = cls._items_from_response(value)
                if found:
                    return found
        for value in response.values():
            if isinstance(value, (dict, list)):
                found = cls._items_from_response(value)
                if found:
                    return found
        return []

    @classmethod
    def _item_ids_from_response(cls, response):
        identifiers = []

        def walk(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if cls._normalize_key(key) in {"configitemid", "configitemids"}:
                        candidates = item if isinstance(item, (list, tuple, set)) else [item]
                        for candidate in candidates:
                            if candidate is not None and not isinstance(candidate, (dict, list)):
                                values = str(candidate).split(",") if isinstance(candidate, str) else [candidate]
                                for val in values:
                                    identifier = str(val).strip()
                                    if identifier and identifier not in identifiers:
                                        identifiers.append(identifier)
                    else:
                        walk(item)
            elif isinstance(value, (list, tuple)):
                for item in value:
                    walk(item)

        walk(response)
        return identifiers

    @classmethod
    def _raise_if_api_error(cls, response, *, domain="cmdb"):
        if not isinstance(response, dict):
            return
        error_parts = []
        error_codes = []

        def walk(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    normalized = cls._normalize_key(key)
                    if normalized == "errorcode" and item:
                        code = str(item).strip()
                        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", code):
                            error_codes.append(code)
                        error_parts.append(code.casefold())
                    if normalized in {"error", "errorcode", "errormessage", "fault"} and item:
                        if isinstance(item, (dict, list)):
                            walk(item)
                        else:
                            error_parts.append(str(item).casefold())
                    elif normalized in {"success", "successful"} and str(item).casefold() in {"0", "false", "no"}:
                        error_parts.append("operation failed")
                    else:
                        walk(item)
            elif isinstance(value, list):
                for item in value:
                    walk(item)

        walk(response)
        if not error_parts:
            return
        combined = " ".join(error_parts)
        safe_code = error_codes[0] if error_codes else ""
        if any(word in combined for word in ("auth", "login", "userlogin", "password", "credential", "session")):
            if domain == "cmdb":
                raise CMDBAuthenticationError(error_code=safe_code, http_status=200)
            raise OTRSAuthenticationError(error_code=safe_code, http_status=200)
        if any(word in combined for word in ("accessdenied", "permission", "forbidden", "notauthorized")):
            if domain == "cmdb":
                raise CMDBAuthenticationError(error_code=safe_code, http_status=200)
            raise OTRSPermissionError(error_code=safe_code, http_status=200)
        if domain == "cmdb":
            raise CMDBInvalidResponseError(error_code=safe_code)
        raise OTRSInvalidResponseError(error_code=safe_code)

    @classmethod
    def _contains_item_ids(cls, response):
        if isinstance(response, dict):
            for key, value in response.items():
                if cls._normalize_key(key) in {"configitemids", "configitemid"}:
                    return isinstance(value, (list, tuple, str, int))
                if isinstance(value, (dict, list)) and cls._contains_item_ids(value):
                    return True
        elif isinstance(response, list):
            return any(cls._contains_item_ids(value) for value in response)
        return False

    @classmethod
    def sanitize_item(cls, item):
        if not isinstance(item, dict):
            return {}
        normalized = {cls._normalize_key(key): value for key, value in item.items()}
        output = {}
        for key in cls.PUBLIC_ITEM_FIELDS[:-1]:
            value = normalized.get(cls._normalize_key(key))
            if value is not None and not cls._is_sensitive(key):
                output[key] = cls._display_value(value)
        attributes = cls._allowed_attributes(normalized.get("cixmldata"))
        if attributes:
            output["CIXMLData"] = attributes
        return output

    @classmethod
    def sanitize_items(cls, items):
        return [cls.sanitize_item(item) for item in items if isinstance(item, dict)]

    @classmethod
    def sanitize_study_items(cls, items):
        return [cls.sanitize_study_item(item) for item in items if isinstance(item, dict)]

    @classmethod
    def sanitize_study_item(cls, item):
        if not isinstance(item, dict):
            return {}
        output = {}
        for key, value in item.items():
            if not key:
                continue
            if cls._is_sensitive(key):
                output[str(key)] = cls._protected_value(value)
            elif cls._normalize_key(key) == "cixmldata":
                attributes = cls._allowed_attributes(value, preserve_sensitive_presence=True)
                if attributes:
                    output["CIXMLData"] = attributes
            else:
                output[str(key)] = cls._sanitize_value(value)
        return output

    @classmethod
    def _allowed_attributes(cls, value, preserve_sensitive_presence=False):
        flattened = {}
        if isinstance(value, str) and value.strip().startswith("<"):
            try:
                root = ET.fromstring(value)
                for element in root.iter():
                    if list(element):
                        continue
                    if element.tag:
                        flattened[element.tag.split("}")[-1]] = (element.text or "").strip()
            except ET.ParseError:
                return {}
        elif isinstance(value, dict):
            def walk(node):
                if isinstance(node, dict):
                    for key, item in node.items():
                        if cls._is_sensitive(key):
                            if preserve_sensitive_presence:
                                flattened[str(key)] = cls._protected_value(item)
                        elif isinstance(item, (dict, list)):
                            walk(item)
                        else:
                            flattened[str(key)] = item
                elif isinstance(node, list):
                    for item in node:
                        walk(item)
            walk(value)
        else:
            return {}
        allowed = {}
        for key, item in flattened.items():
            if key and (preserve_sensitive_presence or not cls._is_sensitive(key)):
                allowed[key] = (
                    cls._protected_value(item)
                    if preserve_sensitive_presence and cls._is_sensitive(key)
                    else cls._display_value(item)
                )
        return allowed

    @classmethod
    def _sanitize_value(cls, value, depth=0):
        if isinstance(value, dict):
            if depth >= 6:
                return "Dados estruturados"
            return {
                str(key): cls._protected_value(item) if cls._is_sensitive(key) else cls._sanitize_value(item, depth + 1)
                for key, item in value.items()
                if key
            }
        if isinstance(value, list):
            if depth >= 6:
                return "Dados estruturados"
            return [cls._sanitize_value(item, depth + 1) for item in value[:500]]
        if isinstance(value, str):
            return value[:1000]
        return value

    @classmethod
    def _protected_value(cls, value):
        if value is None or value == "" or value == [] or value == {}:
            return ""
        return "[PROTEGIDO]"

    @staticmethod
    def _normalize_key(value):
        return "".join(char.lower() for char in str(value) if char.isalnum())

    @classmethod
    def _is_sensitive(cls, key):
        normalized = cls._normalize_key(key)
        return any(part in normalized for part in cls.SENSITIVE_PARTS)

    @staticmethod
    def _display_value(value):
        if isinstance(value, (dict, list)):
            return "Dados estruturados"
        return str(value)[:1000]
