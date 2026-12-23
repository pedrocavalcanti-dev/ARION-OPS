"""Unified Claro PBroker Portal client (collection + registration + diagnostics).

Unifies the legacy scraper.py and claro_registro.py contracts into a single
secret-safe client with explicit external-call guards, timeouts, retries with
backoff, 18-field payload preservation, and simulation support.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone as dt_timezone
import json
import logging
import os
import re
import socket
import time
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from django.utils import timezone

from aplicativos.integracoes.services.errors import IntegrationError

logger = logging.getLogger(__name__)

TZ_BRASIL = ZoneInfo("America/Sao_Paulo")

DEFAULT_PORTAL_URL = "https://nocclaro.com.br/pbroker/#/"
DEFAULT_CLOSED_PORTAL_URL = "https://nocclaro.com.br/pbroker/#/recs-encerradas"
DEFAULT_LOGIN_URL = "https://nocclaro.com.br/pbroker/#/login"
DEFAULT_API_BASE_URL = "https://nocclaro.com.br/Webservice/pbrokerApi/api"

DEFAULT_EMPRESA = "ARION"
DEFAULT_EMPRESA_NOME = "ARION - SIMÉTRICO"
DEFAULT_OPERADOR = "Arion Broker"

PORTAL_DATETIME_FORMATS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%dT%H:%M:%S",
    "%d/%m/%Y %H:%M:%S",
    "%d/%m/%Y %H:%M",
    "%Y-%m-%d",
)

PAYLOAD_REQUIRED_FIELDS = (
    "num_recup",
    "chamado_operadora",
    "pu",
    "observacoes",
    "empresa",
    "empresa_nome",
    "data_abertura",
    "dh_registro_operadora",
)

PAYLOAD_ALL_18_FIELDS = (
    "num_recup",
    "chamado_operadora",
    "pu",
    "observacoes",
    "empresa",
    "empresa_nome",
    "id_broker",
    "operadora_broker_nome",
    "dh_previsao",
    "iten_rec",
    "lp",
    "desig",
    "razao_social",
    "operador",
    "data_abertura",
    "data_retroativa",
    "dh_registro_operadora",
    "cf_tm",
)

PAYLOAD_ALL_FIELDS = (*PAYLOAD_ALL_18_FIELDS, "item_rec")

OBSERVACAO_FORBIDDEN_RE = re.compile(r"[@#$%&*<>^}~]")
_SENSITIVE_DIAG_RE = re.compile(
    r"(?:Bearer\s+[A-Za-z0-9._-]+|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}|(?:password|senha|token|secret|authorization|cookie)\s*[:=]\s*[^\s,;\"']+)",
    re.IGNORECASE,
)


def build_chromium_launch_args() -> list[str]:
    """Return Chromium flags preserving Linux sandbox by default for non-root containers."""
    args = [
        "--disable-blink-features=AutomationControlled",
        "--disable-dev-shm-usage",
    ]
    disable_sandbox = str(os.getenv("CLARO_PBROKER_CHROMIUM_DISABLE_SANDBOX", "") or "").strip().casefold()
    if disable_sandbox in {"1", "true", "yes"}:
        logger.warning(
            "CLARO_PBROKER_CHROMIUM_DISABLE_SANDBOX explicitly enabled; prefer non-root Linux sandbox with seccomp."
        )
        args.append("--no-sandbox")
    return args
class ClaroPBrokerError(IntegrationError):
    safe_message = "Não foi possível concluir a operação no Portal Claro PBroker."

    def __init__(self, *args, diagnostic_meta: dict[str, Any] | None = None, **kwargs):
        self.diagnostic_meta = dict(diagnostic_meta) if isinstance(diagnostic_meta, dict) else {}
        super().__init__(*args, **kwargs)


class ClaroPBrokerDisabledError(ClaroPBrokerError):
    safe_message = "Integração Claro PBroker desabilitada para operações externas reais neste ambiente."


class ClaroPBrokerAuthError(ClaroPBrokerError):
    safe_message = "Falha de autenticação no Portal Claro PBroker. Verifique usuário e senha configurados."


class ClaroPBrokerValidationError(ClaroPBrokerError):
    safe_message = "O Portal Claro rejeitou os dados enviados (validação HTTP 422 ou recusa da API)."


class ClaroPBrokerUnavailableError(ClaroPBrokerError):
    safe_message = "O Portal Claro está temporariamente indisponível."


class ClaroPBrokerRateLimitError(ClaroPBrokerUnavailableError):
    safe_message = "Limite de requisições da API do Portal Claro atingido (HTTP 429); nova tentativa agendada com backoff."

    def __init__(self, *args, retry_after_seconds: int | None = None, **kwargs):
        self.retry_after_seconds = retry_after_seconds
        super().__init__(*args, **kwargs)


class ClaroPBrokerTimeoutError(ClaroPBrokerError):
    safe_message = "Tempo limite excedido ao comunicar com o Portal Claro."


class ClaroPBrokerUncertainSubmitError(ClaroPBrokerError):
    safe_message = "Falha ou timeout após a submissão no Portal Claro; resultado requer reconciliação."


class ClaroPBrokerSecurityChallengeError(ClaroPBrokerError):
    safe_message = "O Portal Claro apresentou verificação adicional de segurança; intervenção humana necessária."


def parse_portal_datetime(value: Any) -> datetime | None:
    """Parse Portal Claro timestamps (America/Sao_Paulo when naive) and normalize to UTC."""
    if value is None:
        return None
    if isinstance(value, datetime):
        aware = value if timezone.is_aware(value) else value.replace(tzinfo=TZ_BRASIL)
        return aware.astimezone(dt_timezone.utc)
    cleaned = str(value).strip()
    if not cleaned:
        return None
    try:
        iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        parsed_iso = datetime.fromisoformat(iso_candidate)
        aware = parsed_iso if timezone.is_aware(parsed_iso) else parsed_iso.replace(tzinfo=TZ_BRASIL)
        return aware.astimezone(dt_timezone.utc)
    except ValueError:
        pass
    for fmt in PORTAL_DATETIME_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=TZ_BRASIL).astimezone(dt_timezone.utc)
        except ValueError:
            continue
    return None


def extract_token_from_payload(payload: Any) -> str | None:
    """Extract Bearer token from Claro login JSON without ever logging its value."""
    if not isinstance(payload, dict):
        return None
    for candidate in (
        payload.get("token"),
        payload.get("data", {}).get("token") if isinstance(payload.get("data"), dict) else None,
        payload.get("data", {}).get("access_token") if isinstance(payload.get("data"), dict) else None,
        payload.get("access_token"),
    ):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    return None


def extract_login_user_meta(payload: Any) -> dict[str, str]:
    """Extract non-sensitive user display metadata (name/company) from Claro login JSON."""
    if not isinstance(payload, dict):
        return {"operator_name": "", "company": ""}
    user_obj = payload.get("user")
    if not isinstance(user_obj, dict) and isinstance(payload.get("data"), dict):
        nested_user = payload["data"].get("user")
        if isinstance(nested_user, dict):
            user_obj = nested_user
    if not isinstance(user_obj, dict):
        return {"operator_name": "", "company": ""}
    operator_name = str(user_obj.get("name_user") or user_obj.get("name") or "").strip()[:100]
    company = str(user_obj.get("company") or user_obj.get("empresa") or "").strip()[:60]
    return {"operator_name": operator_name, "company": company}


def unwrap_rec_detail(data: Any) -> dict[str, Any] | None:
    """Unwrap Claro GET /api/tickets/{num_recup} envelope ({'ticket': {...}} or {'data': {...}})."""
    if not isinstance(data, dict):
        return None
    current = data
    for _ in range(2):
        if isinstance(current.get("ticket"), dict):
            current = current["ticket"]
        elif isinstance(current.get("data"), dict):
            current = current["data"]
        else:
            break
    return current


def strip_closed_rec_secrets(row: dict[str, Any]) -> dict[str, Any]:
    """Strip closing password and any credential-like fields from closed REC payloads."""
    if not isinstance(row, dict):
        return {}
    return {
        key: value
        for key, value in row.items()
        if not any(forbidden in str(key).casefold() for forbidden in ("senha", "password", "token", "secret"))
    }


def sanitize_observacao(value: Any) -> str:
    """Strip characters disallowed by Claro PBroker SPA validation (@ # $ % & * < > ^ } ~)."""
    return OBSERVACAO_FORBIDDEN_RE.sub("", str(value or "")).strip()


def _coerce_positive_int(value: Any, default: int = 1) -> int:
    if value in (None, ""):
        return default
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else default
    except (TypeError, ValueError):
        return default


def format_claro_datetime_hm(value: Any) -> str:
    """Format a Portal Claro datetime or aware datetime as YYYY-MM-DD HH:MM (America/Sao_Paulo)."""
    if value in (None, ""):
        return ""
    if isinstance(value, datetime):
        return timezone.localtime(value, TZ_BRASIL).strftime("%Y-%m-%d %H:%M")
    cleaned = str(value).strip()
    if not cleaned:
        return ""
    parsed = parse_portal_datetime(cleaned)
    if parsed is not None:
        return timezone.localtime(parsed, TZ_BRASIL).strftime("%Y-%m-%d %H:%M")
    return cleaned[:16].replace("T", " ")


def _redact_diagnostic_text(text: Any, *, max_len: int = 240) -> str:
    cleaned = _SENSITIVE_DIAG_RE.sub("[REDACTED]", str(text or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_len]


def sanitize_claro_http_diagnostic(
    status_code: int,
    body_text: str,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a secret-safe diagnostic snapshot for Claro API non-200 or failed responses."""
    diag: dict[str, Any] = {
        "http_status": int(status_code),
        "body_kind": "empty",
    }
    raw = str(body_text or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            diag["body_kind"] = "json"
            diag["response_keys"] = sorted(str(k) for k in parsed.keys())[:20]
            for key in ("success", "message", "error", "exception", "code"):
                if key in parsed and parsed[key] not in (None, ""):
                    diag[f"api_{key}"] = (
                        bool(parsed[key])
                        if key == "success"
                        else _redact_diagnostic_text(parsed[key], max_len=240)
                    )
            if isinstance(parsed.get("errors"), dict):
                safe_errors: dict[str, str] = {}
                for ek, ev in list(parsed["errors"].items())[:10]:
                    if isinstance(ev, list):
                        safe_errors[str(ek)[:60]] = _redact_diagnostic_text("; ".join(str(x) for x in ev[:3]), max_len=160)
                    else:
                        safe_errors[str(ek)[:60]] = _redact_diagnostic_text(ev, max_len=160)
                diag["api_errors"] = safe_errors
        else:
            diag["body_kind"] = "html" if raw.lstrip().startswith("<") else "text"
            title_match = re.search(r"<title[^>]*>(.*?)</title>", raw, re.IGNORECASE | re.DOTALL)
            snippet = title_match.group(1) if title_match else raw
            diag["body_excerpt"] = _redact_diagnostic_text(snippet, max_len=200)

    if isinstance(payload, dict):
        diag["payload_summary"] = {
            "num_recup": str(payload.get("num_recup") or "")[:40],
            "item_rec": payload.get("item_rec"),
            "iten_rec": payload.get("iten_rec"),
            "empresa": str(payload.get("empresa") or "")[:40],
            "empresa_nome": str(payload.get("empresa_nome") or "")[:60],
            "has_data_abertura": bool(str(payload.get("data_abertura") or "").strip()),
            "has_dh_registro_operadora": bool(str(payload.get("dh_registro_operadora") or "").strip()),
            "has_data_retroativa": bool(str(payload.get("data_retroativa") or "").strip()),
            "has_cf_tm": bool(str(payload.get("cf_tm") or "").strip()),
            "field_types": {
                str(k): ("empty" if v in (None, "") else type(v).__name__)
                for k, v in payload.items()
            },
        }
    return diag


def normalize_rec_item(item: dict[str, Any], *, full_symptom: str = "") -> dict[str, Any] | None:
    """Normalize one raw item from GET /api/dashboard/total-recs."""
    if not isinstance(item, dict):
        return None
    rec_id = str(item.get("num_recup", "") or "").strip()
    if not rec_id:
        return None
    symptom_api = str(item.get("sintoma", "") or "").strip()
    symptom_final = str(full_symptom or "").strip() or symptom_api
    item_rec_val = _coerce_positive_int(item.get("item_rec"), default=1)
    num_bilhete_raw = item.get("num_bilhete_item_ot")
    iten_rec_val = _coerce_positive_int(
        num_bilhete_raw if num_bilhete_raw not in (None, "") else item.get("iten_rec"),
        default=1,
    )
    operator_desig = str(
        item.get("designacao_operadora")
        or item.get("acesso_lp_claro")
        or ""
    ).strip()
    meta = {
        "cf_tm": str(item.get("cf_tm", "") or "").strip(),
        "item_rec": item_rec_val,
        "iten_rec": iten_rec_val,
        "operador": str(item.get("operador", "") or "").strip() or DEFAULT_OPERADOR,
        "designacao_acesso": str(item.get("designacao_acesso", "") or "").strip(),
        "acesso_lp_claro": str(item.get("acesso_lp_claro", "") or "").strip(),
    }
    operadora_raw = str(item.get("operadora", "") or "").strip()
    if operadora_raw:
        meta["operadora"] = operadora_raw
    if num_bilhete_raw not in (None, ""):
        meta["num_bilhete_item_ot"] = _coerce_positive_int(num_bilhete_raw, default=iten_rec_val)
    return {
        "rec_id": rec_id,
        "recovery_number": rec_id,
        "claro_designation": str(item.get("designacao", "") or "").strip(),
        "operator_designation": operator_desig,
        "client_raw": str(item.get("cliente") or item.get("nome_cliente") or "").strip(),
        "interface_status": str(item.get("host_interface_status", "") or "").strip(),
        "equipment_status": str(item.get("status", "") or "").strip(),
        "symptom": symptom_final,
        "operator_ticket_external": str(item.get("chamado_operadora", "") or "").strip(),
        "portal_opened_at": parse_portal_datetime(item.get("data_abertura")),
        "operator_registered_at": parse_portal_datetime(item.get("dh_registro_operadora")),
        "portal_updated_at": parse_portal_datetime(
            item.get("atualizacao") or item.get("dh_atualizacao_registro")
        ),
        "claro_payload_meta": meta,
    }


def build_registration_payload(
    record,
    ticket_otrs: str,
    api_data: dict[str, Any] | None = None,
    *,
    operator_name: str = "",
    company: str = "",
) -> dict[str, Any]:
    """Build the full Claro POST /api/tickets/edit/ payload matching the Portal SPA contract.

    Preserves origin ticket metadata (item_rec, num_bilhete_item_ot/iten_rec,
    data_abertura, dh_registro_operadora, data_retroativa, cf_tm, operadora,
    designacao, acesso_lp_claro, nome_cliente) with safe anti-422/anti-500 fallbacks.
    """
    ticket_clean = str(ticket_otrs or "").strip()
    meta = record.claro_payload_meta if isinstance(getattr(record, "claro_payload_meta", None), dict) else {}
    api_info = unwrap_rec_detail(api_data) or {}

    data_abertura_str = ""
    if api_info.get("data_abertura"):
        data_abertura_str = str(api_info["data_abertura"]).strip()
    elif record.portal_opened_at:
        data_abertura_str = timezone.localtime(record.portal_opened_at, TZ_BRASIL).strftime("%Y-%m-%d %H:%M:%S")
    elif record.collected_at:
        data_abertura_str = timezone.localtime(record.collected_at, TZ_BRASIL).strftime("%Y-%m-%d %H:%M:%S")

    raw_dh_registro = str(api_info.get("dh_registro_operadora") or "").strip()
    if raw_dh_registro:
        data_registro_str = format_claro_datetime_hm(raw_dh_registro)
        data_retroativa_str = raw_dh_registro
    elif record.operator_registered_at:
        local_reg = timezone.localtime(record.operator_registered_at, TZ_BRASIL)
        data_registro_str = local_reg.strftime("%Y-%m-%d %H:%M")
        data_retroativa_str = local_reg.strftime("%Y-%m-%d %H:%M:%S")
    else:
        local_now = timezone.localtime(timezone.now(), TZ_BRASIL)
        data_registro_str = local_now.strftime("%Y-%m-%d %H:%M")
        data_retroativa_str = local_now.strftime("%Y-%m-%d %H:%M:%S")

    dh_previsao_str = format_claro_datetime_hm(api_info.get("dh_previsao"))

    item_rec = _coerce_positive_int(
        api_info.get("item_rec") if api_info.get("item_rec") not in (None, "") else meta.get("item_rec"),
        default=1,
    )
    raw_iten = (
        api_info.get("num_bilhete_item_ot")
        if api_info.get("num_bilhete_item_ot") not in (None, "")
        else api_info.get("iten_rec")
        if api_info.get("iten_rec") not in (None, "")
        else meta.get("num_bilhete_item_ot")
        if meta.get("num_bilhete_item_ot") not in (None, "")
        else meta.get("iten_rec")
    )
    iten_rec = _coerce_positive_int(raw_iten, default=1)

    operador = str(
        operator_name
        or api_info.get("operador")
        or meta.get("operador")
        or DEFAULT_OPERADOR
    ).strip()
    empresa = str(company or DEFAULT_EMPRESA).strip()
    empresa_nome = str(
        api_info.get("operadora")
        or meta.get("operadora")
        or DEFAULT_EMPRESA_NOME
    ).strip()
    cf_tm = str(
        api_info.get("cf_tm")
        if api_info.get("cf_tm") is not None
        else meta.get("cf_tm", "") or ""
    ).strip()
    lp_value = str(
        api_info.get("acesso_lp_claro")
        or api_info.get("designacao_operadora")
        or api_info.get("lp_acesso")
        or record.operator_designation
        or ""
    ).strip()
    desig_value = str(api_info.get("designacao") or record.claro_designation or "").strip()
    razao_social = str(
        api_info.get("nome_cliente")
        or api_info.get("cliente")
        or record.client_raw
        or ""
    ).strip()

    payload = {
        "num_recup": str(api_info.get("num_recup") or record.recovery_number or record.rec_id).strip(),
        "chamado_operadora": ticket_clean,
        "pu": ticket_clean,
        "observacoes": sanitize_observacao(f"Em atendimento | Ticket: {ticket_clean}"),
        "empresa": empresa,
        "empresa_nome": empresa_nome,
        "id_broker": "",
        "operadora_broker_nome": "",
        "dh_previsao": dh_previsao_str,
        "item_rec": item_rec,
        "iten_rec": iten_rec,
        "lp": lp_value,
        "desig": desig_value,
        "razao_social": razao_social,
        "operador": operador,
        "data_abertura": data_abertura_str,
        "data_retroativa": data_retroativa_str,
        "dh_registro_operadora": data_registro_str,
        "cf_tm": cf_tm,
    }
    return payload


def validate_registration_payload(payload: dict[str, Any]) -> list[str]:
    """Validate mandatory fields before submitting POST /api/tickets/edit/."""
    missing = []
    for field in PAYLOAD_REQUIRED_FIELDS:
        value = payload.get(field)
        if value is None or not str(value).strip():
            missing.append(field)
    return missing


@dataclass(frozen=True)
class HTTPResponseData:
    status_code: int
    body_text: str
    headers: dict[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        return json.loads(self.body_text) if self.body_text else {}

    def header(self, name: str, default: str = "") -> str:
        needle = name.casefold()
        for key, value in (self.headers or {}).items():
            if str(key).casefold() == needle:
                return str(value)
        return default


@dataclass(frozen=True)
class AvailabilityCheckResult:
    ok: bool
    portal_reachable: bool
    authenticated: bool
    latency_ms: int
    message: str
    error_code: str = ""
    simulation: bool = False


class ClaroPortalClient:
    """Unified, secret-safe client for Claro PBroker portal & REST API."""

    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/123.0.0.0 Safari/537.36"
    )

    def __init__(
        self,
        *,
        username: str = "",
        password: str = "",
        api_base_url: str = DEFAULT_API_BASE_URL,
        portal_url: str = DEFAULT_PORTAL_URL,
        login_url: str = DEFAULT_LOGIN_URL,
        timeout_seconds: int = 30,
        max_retries: int = 2,
        backoff_base_seconds: float = 1.0,
        allow_real_external: bool = False,
        allow_real_read: bool = False,
        http_requester: Callable[..., HTTPResponseData] | None = None,
        login_transport: Callable[[str, str, str, str, int], str] | None = None,
        symptom_fetcher: Callable[[str], str] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self._username = str(username or "").strip()
        self._password = str(password or "")
        self.api_base_url = str(api_base_url or DEFAULT_API_BASE_URL).strip().rstrip("/")
        self.portal_url = str(portal_url or DEFAULT_PORTAL_URL).strip()
        self.login_url = str(login_url or DEFAULT_LOGIN_URL).strip()
        self.timeout_seconds = max(3, min(int(timeout_seconds or 30), 120))
        self.max_retries = max(0, min(int(max_retries if max_retries is not None else 2), 5))
        self.backoff_base_seconds = max(0.0, float(backoff_base_seconds if backoff_base_seconds is not None else 1.0))
        self.allow_real_external = bool(allow_real_external)
        self.allow_real_read = bool(allow_real_read or allow_real_external)
        self._http_requester = http_requester
        self._login_transport = login_transport
        self._symptom_fetcher = symptom_fetcher
        self._sleep = sleep_fn
        self._token: str = ""
        self._session_user_name: str = ""
        self._session_company: str = ""
        self._closed = False
        self._rate_limit_limit: int | None = None
        self._rate_limit_remaining: int | None = None
        self._rate_limit_retry_after: int | None = None
        self._rate_limit_observed_at: float = 0.0

    def rate_limit_snapshot(self) -> dict[str, Any]:
        return {
            "limit": self._rate_limit_limit,
            "remaining": self._rate_limit_remaining,
            "retry_after_seconds": self._rate_limit_retry_after,
            "observed_at": self._rate_limit_observed_at or None,
        }

    def _record_rate_limit(self, response: HTTPResponseData) -> None:
        if not isinstance(response, HTTPResponseData):
            return
        raw_limit = response.header("X-RateLimit-Limit")
        raw_rem = response.header("X-RateLimit-Remaining")
        raw_retry = response.header("Retry-After")
        updated = False
        if raw_limit.isdigit():
            self._rate_limit_limit = int(raw_limit)
            updated = True
        if raw_rem.isdigit():
            self._rate_limit_remaining = int(raw_rem)
            updated = True
        if raw_retry.isdigit():
            self._rate_limit_retry_after = int(raw_retry)
            updated = True
        elif response.status_code != 429:
            self._rate_limit_retry_after = None
        if updated:
            self._rate_limit_observed_at = time.time()

    def __enter__(self) -> "ClaroPortalClient":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _guard_external_access(self, *, write: bool = False) -> None:
        if self._http_requester is None and self._login_transport is None:
            allowed = self.allow_real_external if write else (self.allow_real_read or self.allow_real_external)
            if not allowed:
                raise ClaroPBrokerDisabledError(error_code="real_external_disabled")

    def _validate_https_url(self, url: str) -> str:
        parsed = urlsplit(url)
        if parsed.scheme.casefold() != "https" or not parsed.hostname:
            raise ClaroPBrokerError(
                error_code="invalid_endpoint",
                safe_message="Endpoint Claro PBroker inválido; HTTPS obrigatório.",
            )
        return url

    def _headers(self, *, include_auth: bool = True) -> dict[str, str]:
        origin_parts = urlsplit(self.portal_url)
        origin = f"{origin_parts.scheme}://{origin_parts.netloc}" if origin_parts.scheme and origin_parts.netloc else "https://nocclaro.com.br"
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": origin,
            "Referer": self.portal_url,
            "User-Agent": self.USER_AGENT,
        }
        if include_auth and self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _do_http(self, method: str, url: str, *, payload: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: int | None = None, write: bool = False) -> HTTPResponseData:
        self._guard_external_access(write=write)
        validated_url = self._validate_https_url(url)
        req_timeout = int(timeout or self.timeout_seconds)
        if self._http_requester is not None:
            resp = self._http_requester(
                method=method,
                url=validated_url,
                payload=payload,
                headers=headers or {},
                timeout=req_timeout,
            )
            self._record_rate_limit(resp)
            return resp
        body_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = Request(validated_url, data=body_bytes, headers=headers or {}, method=method.upper())
        try:
            with urlopen(req, timeout=req_timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                safe_headers = {
                    k: v for k, v in (resp.headers.items() if resp.headers else [])
                    if str(k).casefold() in {"x-ratelimit-limit", "x-ratelimit-remaining", "retry-after", "date"}
                }
                result = HTTPResponseData(
                    status_code=int(getattr(resp, "status", 200)),
                    body_text=raw,
                    headers=safe_headers,
                )
                self._record_rate_limit(result)
                return result
        except HTTPError as exc:
            raw = ""
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            safe_headers = {
                k: v for k, v in (exc.headers.items() if exc.headers else [])
                if str(k).casefold() in {"x-ratelimit-limit", "x-ratelimit-remaining", "retry-after", "date"}
            }
            result = HTTPResponseData(status_code=int(exc.code), body_text=raw, headers=safe_headers)
            self._record_rate_limit(result)
            return result
        except (TimeoutError, socket.timeout):
            raise ClaroPBrokerTimeoutError(error_code="http_timeout") from None
        except URLError as exc:
            if isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
                raise ClaroPBrokerTimeoutError(error_code="http_timeout") from None
            raise ClaroPBrokerUnavailableError(error_code="http_connection_error") from None
        except OSError:
            raise ClaroPBrokerUnavailableError(error_code="http_os_error") from None

    def _playwright_login(self) -> str:
        """Obtain Bearer token through authorized SPA login (Playwright headless)."""
        self._guard_external_access()
        if not self._username or not self._password:
            raise ClaroPBrokerAuthError(error_code="missing_credentials")
        if self._login_transport is not None:
            token = self._login_transport(
                self._username,
                self._password,
                self.login_url,
                f"{self.api_base_url}/login",
                self.timeout_seconds,
            )
            if not token or not str(token).strip():
                raise ClaroPBrokerAuthError(error_code="empty_token")
            return str(token).strip()

        try:
            from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
        except ImportError as exc:
            raise ClaroPBrokerUnavailableError(
                error_code="playwright_missing",
                safe_message="Playwright não está disponível neste ambiente para autenticar no Portal Claro.",
            ) from exc

        api_login_url = f"{self.api_base_url}/login".rstrip("/")

        def _is_login_resp(resp) -> bool:
            try:
                return resp.request.method.upper() == "POST" and resp.url.rstrip("/") == api_login_url
            except Exception:
                return False

        timeout_ms = self.timeout_seconds * 1000
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    headless=True,
                    args=build_chromium_launch_args(),
                )
                context = browser.new_context(
                    viewport={"width": 1366, "height": 900},
                    locale="pt-BR",
                    user_agent=self.USER_AGENT,
                    accept_downloads=False,
                )
                page = context.new_page()
                try:
                    page.goto(self.login_url, wait_until="domcontentloaded", timeout=timeout_ms)
                    page.wait_for_timeout(1200)
                    body_snippet = (page.locator("body").inner_text(timeout=3000) or "").casefold()
                    if any(marker in body_snippet for marker in ("captcha", "verify you are human", "cloudflare", "turnstile")):
                        raise ClaroPBrokerSecurityChallengeError(error_code="security_challenge")
                    page.locator('input[type="email"], input[name="email"], input[type="text"]').first.fill(self._username)
                    page.locator('input[type="password"]').first.fill(self._password)
                    with page.expect_response(_is_login_resp, timeout=timeout_ms) as login_info:
                        page.locator('button[type="submit"], button:has-text("Entrar"), button:has-text("Login")').first.click()
                    response = login_info.value
                    if response.status in (502, 503, 504):
                        raise ClaroPBrokerUnavailableError(error_code=f"login_http_{response.status}", http_status=response.status)
                    if response.status != 200:
                        raise ClaroPBrokerAuthError(error_code=f"login_http_{response.status}", http_status=response.status)
                    payload = response.json()
                    token = extract_token_from_payload(payload)
                    if not token:
                        raise ClaroPBrokerAuthError(error_code="token_not_found")
                    user_meta = extract_login_user_meta(payload)
                    self._session_user_name = user_meta.get("operator_name") or ""
                    self._session_company = user_meta.get("company") or ""
                    return token
                finally:
                    browser.close()
        except ClaroPBrokerError:
            raise
        except PlaywrightTimeoutError:
            raise ClaroPBrokerTimeoutError(error_code="playwright_login_timeout") from None
        except Exception:
            raise ClaroPBrokerUnavailableError(error_code="playwright_login_failed") from None

    def authenticate(self, *, force_refresh: bool = False) -> bool:
        if self._token and not force_refresh:
            return True
        self._token = self._playwright_login()
        logger.info("Claro PBroker session authenticated successfully (token redacted).")
        return True

    def logout(self) -> None:
        if not self._token:
            return
        token_present = bool(self._token)
        try:
            self._do_http(
                "POST",
                f"{self.api_base_url}/logout",
                headers=self._headers(include_auth=True),
                timeout=min(15, self.timeout_seconds),
            )
        except Exception:
            logger.debug("Claro PBroker API logout failed gracefully (session=%s).", token_present)
        finally:
            self._token = ""

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.logout()

    def _request_with_retry(self, method: str, path: str, *, payload: dict[str, Any] | None = None, allow_retry: bool = True) -> HTTPResponseData:
        url = f"{self.api_base_url}/{path.lstrip('/')}"
        token_refreshed = False
        attempts_total = (self.max_retries + 1) if allow_retry else 1
        last_error: ClaroPBrokerError | None = None

        for attempt in range(1, attempts_total + 1):
            self.authenticate(force_refresh=False)
            try:
                response = self._do_http(method, url, payload=payload, headers=self._headers(include_auth=True))
            except (ClaroPBrokerTimeoutError, ClaroPBrokerUnavailableError) as exc:
                last_error = exc
                if attempt < attempts_total:
                    self._sleep(self.backoff_base_seconds * (2 ** (attempt - 1)))
                    continue
                raise

            if response.status_code == 401 and not token_refreshed:
                token_refreshed = True
                self._token = ""
                self.authenticate(force_refresh=True)
                continue

            if response.status_code == 429:
                retry_raw = response.header("Retry-After")
                retry_after = int(retry_raw) if retry_raw.isdigit() else None
                last_error = ClaroPBrokerRateLimitError(
                    error_code="http_429",
                    http_status=429,
                    retry_after_seconds=retry_after,
                )
                if attempt < attempts_total:
                    delay = min(float(retry_after) if retry_after is not None else (self.backoff_base_seconds * (2 ** attempt)), 15.0)
                    self._sleep(max(0.5, delay))
                    continue
                raise last_error

            if response.status_code in (502, 503, 504):
                last_error = ClaroPBrokerUnavailableError(
                    error_code=f"http_{response.status_code}",
                    http_status=response.status_code,
                )
                if attempt < attempts_total:
                    self._sleep(self.backoff_base_seconds * (2 ** (attempt - 1)))
                    continue
                raise last_error

            return response

        raise last_error or ClaroPBrokerUnavailableError(error_code="retries_exhausted")

    def check_availability(self) -> AvailabilityCheckResult:
        """Verify portal reachability and authentication without any external writes."""
        started = time.perf_counter()
        try:
            self.authenticate(force_refresh=True)
            response = self._request_with_retry("GET", "dashboard/total-recs?per_page=1", allow_retry=False)
            elapsed = max(0, int((time.perf_counter() - started) * 1000))
            if response.status_code == 200:
                return AvailabilityCheckResult(
                    ok=True,
                    portal_reachable=True,
                    authenticated=True,
                    latency_ms=elapsed,
                    message="Portal Claro acessível e autenticação validada (somente leitura).",
                )
            if response.status_code == 401:
                return AvailabilityCheckResult(
                    ok=False,
                    portal_reachable=True,
                    authenticated=False,
                    latency_ms=elapsed,
                    message="Portal acessível, porém a sessão foi rejeitada (HTTP 401).",
                    error_code="http_401",
                )
            return AvailabilityCheckResult(
                ok=False,
                portal_reachable=response.status_code < 500,
                authenticated=True,
                latency_ms=elapsed,
                message=f"Portal Claro retornou HTTP {response.status_code} no teste de disponibilidade.",
                error_code=f"http_{response.status_code}",
            )
        except ClaroPBrokerError as exc:
            elapsed = max(0, int((time.perf_counter() - started) * 1000))
            return AvailabilityCheckResult(
                ok=False,
                portal_reachable=not isinstance(exc, (ClaroPBrokerUnavailableError, ClaroPBrokerTimeoutError)),
                authenticated=False,
                latency_ms=elapsed,
                message=exc.safe_message,
                error_code=exc.error_code or type(exc).__name__,
            )

    def list_recs(self) -> list[dict[str, Any]]:
        response = self._request_with_retry("GET", "dashboard/total-recs?per_page=all", allow_retry=True)
        if response.status_code == 401:
            raise ClaroPBrokerAuthError(error_code="http_401", http_status=401)
        if response.status_code != 200:
            raise ClaroPBrokerUnavailableError(error_code=f"http_{response.status_code}", http_status=response.status_code)
        try:
            data = response.json()
        except (ValueError, TypeError):
            raise ClaroPBrokerError(
                error_code="invalid_json",
                safe_message="A API do Portal Claro retornou uma resposta JSON inválida na coleta.",
            ) from None
        if isinstance(data, dict):
            rows = data.get("rows", data.get("chamados", []))
        elif isinstance(data, list):
            rows = data
        else:
            rows = []
        return [item for item in rows if isinstance(item, dict)]

    def list_closed_recs(
        self,
        *,
        page: int = 1,
        per_page: int = 100,
        sort_by: str = "dh_fechamento",
        sort_desc: int = 1,
        num_recup: str | None = None,
        chamado_operadora: str | None = None,
    ) -> dict[str, Any]:
        """Read-only query to GET /api/tickets/encerradas with password stripping & rate limit metadata."""
        params: dict[str, str] = {
            "page": str(max(1, int(page or 1))),
            "per_page": str(max(1, min(int(per_page or 100), 100))),
            "sort_by": str(sort_by or "dh_fechamento").strip(),
            "sort_desc": "1" if int(sort_desc) else "0",
        }
        if num_recup:
            params["num_recup"] = str(num_recup).strip()
        if chamado_operadora:
            params["chamado_operadora"] = str(chamado_operadora).strip()
        path = f"tickets/encerradas?{urlencode(params)}"
        response = self._request_with_retry("GET", path, allow_retry=True)
        if response.status_code == 401:
            raise ClaroPBrokerAuthError(error_code="http_401", http_status=401)
        if response.status_code == 429:
            retry_raw = response.header("Retry-After")
            raise ClaroPBrokerRateLimitError(
                error_code="http_429",
                http_status=429,
                retry_after_seconds=int(retry_raw) if retry_raw.isdigit() else None,
            )
        if response.status_code != 200:
            raise ClaroPBrokerUnavailableError(error_code=f"http_{response.status_code}", http_status=response.status_code)
        try:
            data = response.json()
        except (ValueError, TypeError):
            raise ClaroPBrokerError(
                error_code="invalid_json_closed",
                safe_message="A API do Portal Claro retornou resposta JSON inválida no endpoint de RECs encerradas.",
            ) from None
        if isinstance(data, dict):
            raw_rows = data.get("rows", data.get("chamados", []))
            total_val = data.get("total")
            try:
                total = int(total_val) if total_val is not None else len(raw_rows)
            except (TypeError, ValueError):
                total = len(raw_rows)
        elif isinstance(data, list):
            raw_rows = data
            total = len(raw_rows)
        else:
            raw_rows = []
            total = 0
        sanitized_rows = [strip_closed_rec_secrets(item) for item in raw_rows if isinstance(item, dict)]
        return {
            "total": total,
            "page": int(params["page"]),
            "per_page": int(params["per_page"]),
            "rows": sanitized_rows,
            "rate_limit": self.rate_limit_snapshot(),
        }

    def get_rec_detail(self, num_recup: str) -> dict[str, Any] | None:
        safe_id = quote(str(num_recup or "").strip(), safe="")
        if not safe_id:
            return None
        response = self._request_with_retry("GET", f"tickets/{safe_id}", allow_retry=True)
        if response.status_code == 404:
            return None
        if response.status_code == 401:
            raise ClaroPBrokerAuthError(error_code="http_401", http_status=401)
        if response.status_code != 200:
            raise ClaroPBrokerUnavailableError(error_code=f"http_{response.status_code}", http_status=response.status_code)
        try:
            data = response.json()
        except (ValueError, TypeError):
            return None
        return unwrap_rec_detail(data)

    def extract_full_symptom(self, rec_id: str, *, fallback_symptom: str = "", detail_data: dict[str, Any] | None = None) -> str:
        """Prefer API detail symptom, then optional modal fetcher, then list fallback."""
        detail = detail_data if isinstance(detail_data, dict) else None
        if detail is None:
            try:
                detail = self.get_rec_detail(rec_id)
            except ClaroPBrokerError:
                detail = None
        if isinstance(detail, dict):
            api_symptom = str(detail.get("sintoma", "") or "").strip()
            if api_symptom and len(api_symptom) >= len(str(fallback_symptom or "").strip()):
                return api_symptom
        if self._symptom_fetcher is not None:
            try:
                modal_symptom = str(self._symptom_fetcher(rec_id) or "").strip()
                if modal_symptom:
                    return modal_symptom
            except Exception:
                logger.warning("Claro PBroker symptom fallback modal failed for rec_id=%s.", rec_id)
        return str(fallback_symptom or "").strip()

    def register_ticket(self, record, ticket_otrs: str, *, api_data: dict[str, Any] | None = None) -> dict[str, Any]:
        """Submit POST /api/tickets/edit/ using the validated Claro SPA/API payload.

        Refreshes Bearer token once on HTTP 401 (rejected before write).
        Does NOT blindly retry after POST transmission errors to prevent duplicate/ambiguous writes.
        """
        self.authenticate(force_refresh=False)
        payload = build_registration_payload(
            record,
            ticket_otrs,
            api_data=api_data,
            operator_name=self._session_user_name,
            company=self._session_company,
        )
        missing = validate_registration_payload(payload)
        if missing:
            raise ClaroPBrokerValidationError(
                error_code="missing_required_fields",
                safe_message=f"Campos obrigatórios ausentes para registro na Claro: {', '.join(missing)}.",
            )

        url = f"{self.api_base_url}/tickets/edit/"
        response = None
        for auth_attempt in range(2):
            try:
                response = self._do_http("POST", url, payload=payload, headers=self._headers(include_auth=True), write=True)
            except (ClaroPBrokerTimeoutError, ClaroPBrokerUnavailableError) as exc:
                # Timeout or dropped socket during POST may have committed remotely.
                raise ClaroPBrokerUncertainSubmitError(
                    error_code=f"post_{exc.error_code or 'uncertain'}",
                    safe_message="Falha ou timeout após submissão à Claro; verificar origem antes de tentar novamente.",
                ) from None
            if response.status_code == 401 and auth_attempt == 0:
                self._token = ""
                self.authenticate(force_refresh=True)
                payload = build_registration_payload(
                    record,
                    ticket_otrs,
                    api_data=api_data,
                    operator_name=self._session_user_name,
                    company=self._session_company,
                )
                continue
            break

        assert response is not None
        if response.status_code == 401:
            diag = sanitize_claro_http_diagnostic(401, response.body_text, payload)
            logger.warning("Claro PBroker POST /tickets/edit/ HTTP 401 rec=%s diag=%s", payload["num_recup"], diag)
            raise ClaroPBrokerAuthError(error_code="http_401", http_status=401, diagnostic_meta=diag)
        if response.status_code == 422:
            diag = sanitize_claro_http_diagnostic(422, response.body_text, payload)
            logger.warning("Claro PBroker POST /tickets/edit/ HTTP 422 rec=%s diag=%s", payload["num_recup"], diag)
            api_msg = diag.get("api_message") or ""
            suffix = f" ({api_msg})" if api_msg else ""
            raise ClaroPBrokerValidationError(
                error_code="http_422",
                http_status=422,
                safe_message=f"Portal Claro retornou HTTP 422 (erro de validação de payload){suffix}."[:240],
                diagnostic_meta=diag,
            )
        if response.status_code in (502, 503, 504):
            diag = sanitize_claro_http_diagnostic(response.status_code, response.body_text, payload)
            logger.warning("Claro PBroker POST /tickets/edit/ HTTP %s rec=%s diag=%s", response.status_code, payload["num_recup"], diag)
            raise ClaroPBrokerUnavailableError(
                error_code=f"http_{response.status_code}",
                http_status=response.status_code,
                safe_message=f"Portal Claro indisponível (HTTP {response.status_code}) ao registrar chamado.",
                diagnostic_meta=diag,
            )
        if response.status_code != 200:
            diag = sanitize_claro_http_diagnostic(response.status_code, response.body_text, payload)
            logger.warning("Claro PBroker POST /tickets/edit/ HTTP %s rec=%s diag=%s", response.status_code, payload["num_recup"], diag)
            api_detail = diag.get("api_message") or diag.get("api_error") or diag.get("body_excerpt") or ""
            suffix = f" ({api_detail})" if api_detail else ""
            raise ClaroPBrokerError(
                error_code=f"http_{response.status_code}",
                http_status=response.status_code,
                safe_message=f"Portal Claro retornou HTTP {response.status_code} ao registrar chamado{suffix}."[:240],
                diagnostic_meta=diag,
            )

        try:
            data = response.json()
        except (ValueError, TypeError):
            diag = sanitize_claro_http_diagnostic(response.status_code, response.body_text, payload)
            raise ClaroPBrokerUncertainSubmitError(
                error_code="invalid_json_post_submit",
                safe_message="Resposta não-JSON após submissão na Claro; reconciliação necessária.",
                diagnostic_meta=diag,
            ) from None

        if not isinstance(data, dict) or not data.get("success"):
            diag = sanitize_claro_http_diagnostic(response.status_code, response.body_text, payload)
            logger.warning("Claro PBroker POST /tickets/edit/ success=false rec=%s diag=%s", payload["num_recup"], diag)
            api_msg = diag.get("api_message") or ""
            suffix = f" ({api_msg})" if api_msg else ""
            raise ClaroPBrokerValidationError(
                error_code="api_success_false",
                http_status=200,
                safe_message=f"Portal Claro respondeu HTTP 200 com success=false{suffix}."[:240],
                diagnostic_meta=diag,
            )
        return {"payload": payload, "response": data}


def default_simulated_fixtures() -> list[dict[str, Any]]:
    """Deterministic sanitized fixtures for DEV / simulation mode."""
    return [
        {
            "num_recup": "990001",
            "designacao": "SPO-CLARO-SIM-0001",
            "designacao_operadora": "BL0000990001",
            "cliente": "BCO BRASIL",
            "host_interface_status": "down",
            "status": "A",
            "sintoma": "[SIMULAÇÃO] Queda de enlace principal sem resposta ICMP no CPE.",
            "data_abertura": "2026-12-22 09:00:00",
            "dh_registro_operadora": "2026-12-22 09:05:00",
            "atualizacao": "2026-12-22 09:10:00",
            "chamado_operadora": "",
            "iten_rec": 1,
            "operador": "Arion Broker",
            "cf_tm": "",
        },
        {
            "num_recup": "990002",
            "designacao": "RJO-CLARO-SIM-0002",
            "designacao_operadora": "BL0000990002",
            "cliente": "ECT",
            "host_interface_status": "down",
            "status": "A",
            "sintoma": "[SIMULAÇÃO] Intermitência severa e perda de pacotes acima de 40%.",
            "data_abertura": "2026-12-22 09:15:00",
            "dh_registro_operadora": "2026-12-22 09:18:00",
            "atualizacao": "2026-12-22 09:20:00",
            "chamado_operadora": "",
            "iten_rec": 1,
            "operador": "Arion Broker",
            "cf_tm": "",
        },
    ]


class SimulatedClaroPortalClient(ClaroPortalClient):
    """Deterministic in-memory simulator for DEV, dry-run, and test scenarios."""

    def __init__(
        self,
        *,
        fixtures: list[dict[str, Any]] | None = None,
        closed_fixtures: list[dict[str, Any]] | None = None,
        edit_fault: Exception | None = None,
        list_fault: Exception | None = None,
        closed_fault: Exception | None = None,
        detail_overrides: dict[str, dict[str, Any]] | None = None,
        post_edit_commit: bool = True,
        rate_limit_limit: int = 200,
        rate_limit_remaining: int = 190,
    ):
        super().__init__(
            username="sim-user",
            password="sim-password",
            allow_real_external=False,
        )
        self._store: dict[str, dict[str, Any]] = {}
        for item in (fixtures if fixtures is not None else default_simulated_fixtures()):
            key = str(item.get("num_recup", "")).strip()
            if key:
                self._store[key] = dict(item)
        self._closed_store: list[dict[str, Any]] = [
            strip_closed_rec_secrets(dict(item))
            for item in (closed_fixtures or [])
            if isinstance(item, dict)
        ]
        self._edit_fault = edit_fault
        self._list_fault = list_fault
        self._closed_fault = closed_fault
        self._detail_overrides = dict(detail_overrides or {})
        self._post_edit_commit = post_edit_commit
        self._rate_limit_limit = rate_limit_limit
        self._rate_limit_remaining = rate_limit_remaining
        self.submitted_payloads: list[dict[str, Any]] = []
        self.closed_queries: list[dict[str, Any]] = []

    def authenticate(self, *, force_refresh: bool = False) -> bool:
        self._token = "simulated-session-token"
        return True

    def logout(self) -> None:
        self._token = ""

    def check_availability(self) -> AvailabilityCheckResult:
        if self._list_fault:
            err = self._list_fault
            return AvailabilityCheckResult(
                ok=False,
                portal_reachable=False,
                authenticated=False,
                latency_ms=5,
                message=getattr(err, "safe_message", "Falha simulada de disponibilidade."),
                error_code=getattr(err, "error_code", "simulated_error"),
                simulation=True,
            )
        return AvailabilityCheckResult(
            ok=True,
            portal_reachable=True,
            authenticated=True,
            latency_ms=4,
            message="Modo de simulação ativo: cliente Claro PBroker validado localmente sem acesso externo.",
            simulation=True,
        )

    def list_recs(self) -> list[dict[str, Any]]:
        if self._list_fault:
            raise self._list_fault
        return [dict(item) for item in self._store.values()]

    def list_closed_recs(
        self,
        *,
        page: int = 1,
        per_page: int = 100,
        sort_by: str = "dh_fechamento",
        sort_desc: int = 1,
        num_recup: str | None = None,
        chamado_operadora: str | None = None,
    ) -> dict[str, Any]:
        self.closed_queries.append({
            "page": page,
            "per_page": per_page,
            "sort_by": sort_by,
            "sort_desc": sort_desc,
            "num_recup": num_recup,
            "chamado_operadora": chamado_operadora,
        })
        if self._closed_fault:
            raise self._closed_fault
        items = [strip_closed_rec_secrets(dict(i)) for i in self._closed_store]
        if num_recup:
            needle = str(num_recup).strip()
            items = [i for i in items if str(i.get("num_recup", "")).strip() == needle]
        if chamado_operadora:
            needle = str(chamado_operadora).strip()
            items = [i for i in items if str(i.get("chamado_operadora", "")).strip() == needle]
        if sort_by in {"dh_fechamento", "data_abertura"}:
            items.sort(key=lambda r: str(r.get(sort_by) or ""), reverse=bool(sort_desc))
        total = len(items)
        p = max(1, int(page or 1))
        pp = max(1, min(int(per_page or 100), 100))
        start = (p - 1) * pp
        sliced = items[start : start + pp]
        if self._rate_limit_remaining is not None and self._rate_limit_remaining > 0:
            self._rate_limit_remaining -= 1
        return {
            "total": total,
            "page": p,
            "per_page": pp,
            "rows": sliced,
            "rate_limit": self.rate_limit_snapshot(),
        }

    def get_rec_detail(self, num_recup: str) -> dict[str, Any] | None:
        key = str(num_recup or "").strip()
        if key in self._detail_overrides:
            unwrapped = unwrap_rec_detail(self._detail_overrides[key])
            return dict(unwrapped) if isinstance(unwrapped, dict) else None
        item = self._store.get(key)
        return dict(item) if item else None

    def register_ticket(self, record, ticket_otrs: str, *, api_data: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = build_registration_payload(record, ticket_otrs, api_data=api_data)
        missing = validate_registration_payload(payload)
        if missing:
            raise ClaroPBrokerValidationError(
                error_code="missing_required_fields",
                safe_message=f"Campos obrigatórios ausentes para registro na Claro: {', '.join(missing)}.",
            )
        self.submitted_payloads.append(dict(payload))
        if self._edit_fault:
            raise self._edit_fault
        if self._post_edit_commit:
            key = payload["num_recup"]
            entry = self._store.setdefault(key, {"num_recup": key})
            entry["chamado_operadora"] = payload["chamado_operadora"]
            entry["pu"] = payload["pu"]
            entry["observacoes"] = payload["observacoes"]
        return {"payload": payload, "response": {"success": True, "simulated": True}}
