"""Centralized designation eligibility & CMDB link correlation rules for Claro PBroker.

Only RECs whose operator designation strictly matches an authorized Claro/ARION
circuit standard may proceed to email solicitation or Claro ticket registration:
  - BL + digits (e.g. BL300000097058, BL302131)
  - BD + digits (e.g. BD21313)
  - CLARO.<UF>.<DESIGNATION> (e.g. CLARO.SP.BLIVR000608, CLARO.AL.BLIVR000699)

Any non-conforming value (empty, ARIONF1073, ARIONN222, ARION222, unknown codes)
is blocked on the backend across collection, worker automation, manual dispatch,
batch actions, reprocessing, and Portal Claro registration.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

from django.db import transaction
from django.db.models import Q

from aplicativos.integracoes.models import CMDBLinkMirror
from aplicativos.integracoes.services.project_names import canonical_project_name, project_comparison_key

from ..models import AUTOMATED_RESPONSIBLE_LABEL, ClaroPBrokerRecord, ClaroPBrokerState

VALID_BR_UFS = frozenset({
    "AC", "AL", "AM", "AP", "BA", "CE", "DF", "ES", "GO",
    "MA", "MG", "MS", "MT", "PA", "PB", "PE", "PI", "PR",
    "RJ", "RN", "RO", "RR", "RS", "SC", "SE", "SP", "TO",
})

PATTERN_BL_RE = re.compile(r"^BL\d+$")
PATTERN_BD_RE = re.compile(r"^BD\d+$")
PATTERN_CLARO_UF_RE = re.compile(r"^CLARO\.([A-Z]{2})\.([A-Z0-9][A-Z0-9_-]{2,})$")
ARION_PREFIX_RE = re.compile(r"^ARION[A-Z0-9_-]*$")


@dataclass(frozen=True)
class DesignationEligibilityResult:
    eligible: bool
    normalized_designation: str
    matched_pattern: str
    reason_code: str
    reason: str
    cmdb_status: str = "skipped"
    cmdb_matches_count: int = 0
    cmdb_link: dict[str, Any] | None = None
    requires_human_review: bool = False
    human_review_reason: str = ""

    def to_meta_dict(self) -> dict[str, Any]:
        return {
            "eligible": self.eligible,
            "normalized_designation": self.normalized_designation,
            "matched_pattern": self.matched_pattern,
            "reason_code": self.reason_code,
            "reason": self.reason,
            "cmdb_status": self.cmdb_status,
            "cmdb_matches_count": self.cmdb_matches_count,
            "cmdb_link": self.cmdb_link,
            "requires_human_review": self.requires_human_review,
            "human_review_reason": self.human_review_reason,
        }


def normalize_operator_designation(raw_value: str | None) -> str:
    """Normalize outer whitespace and uppercase without ever altering invalid tokens into valid ones."""
    return str(raw_value or "").strip().upper()


def _is_active_cmdb_ci(link: CMDBLinkMirror) -> bool:
    dep_type = str(getattr(link, "deployment_state_type", "") or "").strip().casefold()
    dep_name = str(getattr(link, "deployment_state", "") or "").strip().casefold()
    if dep_type == "productive":
        return True
    if any(marker in dep_name for marker in ("cancel", "desativ", "inativ", "retirad", "baixad")):
        return False
    return True


def _serialize_cmdb_link(link: CMDBLinkMirror, *, duplicate_ci_numbers: list[str] | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": link.pk,
        "source_number": str(link.source_number or ""),
        "designation": str(link.designation or ""),
        "operator_designation": str(link.operator_designation or ""),
        "business_project": str(link.business_project or ""),
        "operator": str(link.operator.name if link.operator_id else ""),
    }
    if duplicate_ci_numbers and len(duplicate_ci_numbers) > 1:
        data["duplicate_ci_count"] = len(duplicate_ci_numbers)
        data["duplicate_ci_numbers"] = duplicate_ci_numbers
    return data


def _correlate_cmdb_link(
    normalized_designation: str,
    *,
    claro_designation: str = "",
) -> tuple[str, int, dict[str, Any] | None, bool, str]:
    """Correlate a valid designation against the active local CMDB mirror."""
    active_qs = CMDBLinkMirror.objects.filter(is_present_in_source=True)
    if not active_qs.exists():
        return "mirror_empty", 0, None, False, ""

    matches = list(
        active_qs.select_related("operator")
        .filter(
            Q(designation__iexact=normalized_designation)
            | Q(operator_designation__iexact=normalized_designation)
        )[:10]
    )
    if len(matches) > 1:
        productive = [m for m in matches if _is_active_cmdb_ci(m)]
        if productive:
            matches = productive

    claro_clean = str(claro_designation or "").strip()
    if len(matches) > 1 and claro_clean:
        narrowed = [
            m for m in matches
            if (m.operator_designation or "").strip().casefold() == claro_clean.casefold()
            or (m.designation or "").strip().casefold() == claro_clean.casefold()
        ]
        if len(narrowed) == 1:
            matches = narrowed

    if len(matches) == 1:
        link = matches[0]
        return (
            "matched",
            1,
            _serialize_cmdb_link(link),
            False,
            "",
        )

    if len(matches) > 1:
        # Check whether multiple CMDB CIs are duplicate records of the exact same
        # operational circuit (same canonical project, no conflicting operator,
        # no conflicting operator_designation, and corroborated by same circuit or location).
        placeholder_values = {"", "n/a", "na", "nao informado", "não informado", "-"}
        projects = {
            project_comparison_key(canonical_project_name(m.business_project))
            for m in matches
            if str(m.business_project or "").strip()
        }
        operators = {
            str(m.operator.name if m.operator_id else "").strip().casefold()
            for m in matches
            if m.operator_id and str(m.operator.name or "").strip()
        }
        op_desigs = {
            str(m.operator_designation or "").strip().upper()
            for m in matches
            if str(m.operator_designation or "").strip().casefold() not in placeholder_values
        }
        locations = {
            (str(m.state or "").strip().upper(), str(m.city or "").strip().upper())
            for m in matches
            if str(m.state or "").strip() or str(m.city or "").strip()
        }
        circuits = {
            str(m.circuit or "").strip().upper()
            for m in matches
            if str(m.circuit or "").strip()
        }
        corroborated = bool(circuits or locations or operators)
        same_operational_circuit = (
            corroborated
            and len(projects) == 1
            and len(operators) <= 1
            and len(op_desigs) <= 1
            and len(locations) <= 1
            and len(circuits) <= 1
        )
        if same_operational_circuit:
            ordered = sorted(
                matches,
                key=lambda m: (
                    getattr(m, "source_last_seen_at", None) is not None,
                    str(getattr(m, "source_number", "") or ""),
                    m.pk,
                ),
                reverse=True,
            )
            ci_numbers = [str(m.source_number or "") for m in ordered if str(m.source_number or "").strip()]
            return (
                "matched",
                len(ordered),
                _serialize_cmdb_link(ordered[0], duplicate_ci_numbers=ci_numbers),
                False,
                "",
            )

        return (
            "ambiguous",
            len(matches),
            None,
            True,
            (
                f"Designação '{normalized_designation}' corresponde a {len(matches)} links ativos divergentes no CMDB; "
                "revisão humana obrigatória antes da abertura automática."
            ),
        )

    return (
        "not_found",
        0,
        None,
        True,
        (
            f"Designação '{normalized_designation}' válida pelo padrão, porém sem link correspondente no espelho CMDB; "
            "encaminhada para revisão humana antes da abertura automática."
        ),
    )


def evaluate_designation_eligibility(
    operator_designation: str | None,
    *,
    claro_designation: str = "",
    check_cmdb: bool = True,
) -> DesignationEligibilityResult:
    """Validate whether an operator designation is eligible for Claro PBroker solicitation/registration."""
    normalized = normalize_operator_designation(operator_designation)
    if not normalized:
        return DesignationEligibilityResult(
            eligible=False,
            normalized_designation="",
            matched_pattern="",
            reason_code="empty_designation",
            reason="Designação operadora (BL/BD/CLARO) ausente; abertura e envio bloqueados por regra de elegibilidade.",
        )

    if any(ch.isspace() for ch in normalized):
        return DesignationEligibilityResult(
            eligible=False,
            normalized_designation=normalized,
            matched_pattern="",
            reason_code="invalid_designation_format",
            reason=(
                f"Designação '{normalized}' contém espaços internos e está fora do padrão autorizado "
                "(BL+números, BD+números ou CLARO.UF.DESIGNAÇÃO)."
            ),
        )

    if ARION_PREFIX_RE.fullmatch(normalized):
        return DesignationEligibilityResult(
            eligible=False,
            normalized_designation=normalized,
            matched_pattern="",
            reason_code="arion_internal_designation",
            reason=(
                f"Designação '{normalized}' fora do padrão operacional Claro "
                "(identificador interno ARION); abertura e envio bloqueados."
            ),
        )

    matched_pattern = ""
    if PATTERN_BL_RE.fullmatch(normalized):
        matched_pattern = "BL"
    elif PATTERN_BD_RE.fullmatch(normalized):
        matched_pattern = "BD"
    else:
        claro_match = PATTERN_CLARO_UF_RE.fullmatch(normalized)
        if claro_match:
            uf = claro_match.group(1)
            if uf not in VALID_BR_UFS:
                return DesignationEligibilityResult(
                    eligible=False,
                    normalized_designation=normalized,
                    matched_pattern="",
                    reason_code="invalid_claro_uf",
                    reason=(
                        f"Designação '{normalized}' possui UF '{uf}' inválida no padrão "
                        "CLARO.UF.DESIGNAÇÃO; abertura bloqueada."
                    ),
                )
            matched_pattern = "CLARO_UF"

    if not matched_pattern:
        return DesignationEligibilityResult(
            eligible=False,
            normalized_designation=normalized,
            matched_pattern="",
            reason_code="invalid_designation_format",
            reason=(
                f"Designação '{normalized}' fora do padrão autorizado "
                "(BL+números, BD+números ou CLARO.UF.DESIGNAÇÃO); abertura e envio bloqueados."
            ),
        )

    cmdb_status = "skipped"
    cmdb_count = 0
    cmdb_link = None
    requires_review = False
    review_reason = ""
    if check_cmdb:
        cmdb_status, cmdb_count, cmdb_link, requires_review, review_reason = _correlate_cmdb_link(
            normalized,
            claro_designation=claro_designation,
        )

    return DesignationEligibilityResult(
        eligible=True,
        normalized_designation=normalized,
        matched_pattern=matched_pattern,
        reason_code="ok",
        reason=f"Designação '{normalized}' elegível pelo padrão {matched_pattern}.",
        cmdb_status=cmdb_status,
        cmdb_matches_count=cmdb_count,
        cmdb_link=cmdb_link,
        requires_human_review=requires_review,
        human_review_reason=review_reason,
    )


def evaluate_record_eligibility(
    record: ClaroPBrokerRecord,
    *,
    check_cmdb: bool = True,
) -> DesignationEligibilityResult:
    return evaluate_designation_eligibility(
        record.operator_designation,
        claro_designation=record.claro_designation,
        check_cmdb=check_cmdb,
    )


def reconcile_record_eligibility(
    record: ClaroPBrokerRecord,
    *,
    actor=None,
    actor_label: str = AUTOMATED_RESPONSIBLE_LABEL,
    run=None,
) -> tuple[bool, DesignationEligibilityResult]:
    """Re-evaluate an existing record and transition non-terminal ineligible RECs to BLOCKED_DESIGNATION."""
    from .state_machine import record_pbroker_event

    result = evaluate_record_eligibility(record, check_cmdb=True)
    meta = dict(record.claro_payload_meta or {}) if isinstance(record.claro_payload_meta, dict) else {}
    meta["eligibility"] = result.to_meta_dict()

    with transaction.atomic():
        locked = ClaroPBrokerRecord.objects.select_for_update().get(pk=record.pk)
        previous_state = locked.state
        locked.claro_payload_meta = meta

        if not result.eligible and locked.state not in {
            ClaroPBrokerState.REGISTERED,
            ClaroPBrokerState.DISCARDED,
            ClaroPBrokerState.BLOCKED_DESIGNATION,
        }:
            locked.state = ClaroPBrokerState.BLOCKED_DESIGNATION
            locked.last_error = result.reason[:240]
            locked.last_error_code = "designation_ineligible"
            locked.next_attempt_at = None
            locked.save(update_fields=(
                "state",
                "last_error",
                "last_error_code",
                "next_attempt_at",
                "claro_payload_meta",
                "updated_at",
            ))
            record_pbroker_event(
                record=locked,
                action="DESIGNATION_BLOCKED",
                previous_state=previous_state,
                new_state=locked.state,
                actor=actor,
                actor_label=actor_label,
                justification=result.reason,
                metadata={
                    "normalized_designation": result.normalized_designation,
                    "reason_code": result.reason_code,
                },
                run=run,
                audit_description=f"REC {locked.rec_id} bloqueada: designação fora do padrão ({result.normalized_designation or 'vazia'})",
            )
            return True, result

        locked.save(update_fields=("claro_payload_meta", "updated_at"))
        return False, result
