"""Public service facade for emergency exemption requisition adjudication."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

from surgical_suture_recall.core import ReasonCode, SterileSQLiteStore, SutureRecallError
from surgical_suture_recall.emergency_exemption.contracts import (
    ADMISSION_ADMITTED,
    ADMISSION_EXEMPTED_RELEASE,
    ADMISSION_HELD,
    GRANT_STATUS_ACTIVE,
    GRANT_WILDCARD_FAMILY,
    DeptCatalogGrant,
    EmergencyReceipt,
    EmergencyRequisitionRequest,
    ExemptionBasisVerdict,
    LotAdmissionVerdict,
)
from surgical_suture_recall.emergency_exemption.exemption_store import EmergencyExemptionStore
from surgical_suture_recall.eto_sterile_ban_gate import (
    BASIS_SCOPE_DEPT_SCOPED,
    BanDecision,
    EtOSterileBanService,
)
from surgical_suture_recall.sterile_policy_store import SterilePolicySnapshot
from surgical_suture_recall.suture_spec_lexer import SutureSpecRecord

# Only dept-scoped allocation blocks may be waived by a single-dept emergency permit;
# intrinsic sterilization hazards and hospital-wide rules always remain in force.
WAIVABLE_REASON_CODES: frozenset[str] = frozenset({ReasonCode.DEPT_ALLOCATION_BLOCK.value})


def resolve_governing_grant(
    grants: tuple[DeptCatalogGrant, ...],
    material_family: str,
) -> DeptCatalogGrant | None:
    """Pick the grant governing (dept, family): a specific grant overrides the wildcard."""
    specific: DeptCatalogGrant | None = None
    wildcard: DeptCatalogGrant | None = None
    for grant in grants:
        if grant.material_family == material_family:
            specific = grant
        elif grant.material_family == GRANT_WILDCARD_FAMILY:
            wildcard = grant
    return specific if specific is not None else wildcard


def build_lot_verdict(
    record: SutureSpecRecord,
    decision: BanDecision,
    grant: DeptCatalogGrant | None,
    department: str,
) -> LotAdmissionVerdict:
    """Adjudicate one lot: release first only when every ban basis is grant-waivable."""
    if not decision.is_banned:
        return LotAdmissionVerdict(
            sku_id=record.sku_id,
            lot_no=record.lot_no,
            admission=ADMISSION_ADMITTED,
            release_first=True,
            primary_code=ReasonCode.ELIGIBLE_ACTIVE.value,
            bases=(
                ExemptionBasisVerdict(
                    basis_code=ReasonCode.ELIGIBLE_ACTIVE.value,
                    source_rule_id="GATE-PASS",
                    scope="NONE",
                    waivable=False,
                    covered_by_grant=False,
                    detail=decision.reason_detail,
                ),
            ),
        )

    grant_active = grant is not None and grant.status == GRANT_STATUS_ACTIVE
    bases: list[ExemptionBasisVerdict] = []
    first_uncovered_sterile_code: str | None = None
    for basis in decision.ban_bases:
        waivable = (
            basis.scope == BASIS_SCOPE_DEPT_SCOPED
            and basis.basis_code in WAIVABLE_REASON_CODES
            and basis.department == department
        )
        covered = waivable and grant_active
        if not waivable and first_uncovered_sterile_code is None:
            first_uncovered_sterile_code = basis.basis_code
        bases.append(
            ExemptionBasisVerdict(
                basis_code=basis.basis_code,
                source_rule_id=basis.source_rule_id,
                scope=basis.scope,
                waivable=waivable,
                covered_by_grant=covered,
                detail=basis.detail,
            )
        )

    if first_uncovered_sterile_code is None and grant_active:
        # Every containment basis is a dept-scoped allocation block covered by the
        # live permit: emergency release may proceed without hospital-wide re-review.
        return LotAdmissionVerdict(
            sku_id=record.sku_id,
            lot_no=record.lot_no,
            admission=ADMISSION_EXEMPTED_RELEASE,
            release_first=True,
            primary_code=ReasonCode.EMERGENCY_EXEMPTED_RELEASE.value,
            bases=tuple(bases),
            grant_epoch=grant.grant_epoch if grant else None,
            grant_material_family=grant.material_family if grant else None,
        )

    if first_uncovered_sterile_code is not None:
        primary_code = first_uncovered_sterile_code
    elif grant is None:
        primary_code = ReasonCode.DEPT_GRANT_MISSING.value
    else:
        primary_code = ReasonCode.DEPT_GRANT_REVOKED.value
    return LotAdmissionVerdict(
        sku_id=record.sku_id,
        lot_no=record.lot_no,
        admission=ADMISSION_HELD,
        release_first=False,
        primary_code=primary_code,
        bases=tuple(bases),
        grant_epoch=grant.grant_epoch if grant else None,
        grant_material_family=grant.material_family if grant else None,
    )


class EmergencyExemptionService:
    """Adjudicates emergency requisitions and persists idempotent per-lot receipts."""

    def __init__(self, db_store: SterileSQLiteStore, gate: EtOSterileBanService) -> None:
        self._store = EmergencyExemptionStore(db_store)
        self._gate = gate

    def grant_dept_catalog(
        self,
        department: str,
        material_family: str = GRANT_WILDCARD_FAMILY,
    ) -> DeptCatalogGrant:
        """Issue or refresh a department catalog authorization."""
        return self._store.upsert_grant(department, material_family)

    def revoke_dept_catalog(
        self,
        department: str,
        material_family: str = GRANT_WILDCARD_FAMILY,
    ) -> DeptCatalogGrant | None:
        """Revoke a department catalog authorization; unreleased requisitions see it."""
        return self._store.revoke_grant(department, material_family)

    def list_dept_grants(self, department: str | None = None) -> tuple[DeptCatalogGrant, ...]:
        """List catalog grants for one department or the whole hospital."""
        return self._store.fetch_grants(department)

    def get_receipt(self, requisition_id: str) -> EmergencyReceipt | None:
        """Fetch the stored receipt for a requisition, or None if never submitted."""
        return self._store.load_receipt(requisition_id)

    def receipt_count(self) -> int:
        """Return number of persisted receipts (idempotency guard observable)."""
        return self._store.count_receipts()

    def submit_requisition(
        self,
        request: EmergencyRequisitionRequest,
        *,
        policy: SterilePolicySnapshot,
        records_by_sku: dict[str, SutureSpecRecord],
    ) -> EmergencyReceipt:
        """Adjudicate an emergency requisition and persist its receipt exactly once.

        Retrying the same ``requisition_id`` returns the stored receipt flagged as
        ``idempotent_replay`` without writing a new one.
        """
        existing = self._store.load_receipt(request.requisition_id)
        if existing is not None:
            return replace(existing, idempotent_replay=True)

        dept = request.department.upper()
        decisions: dict[str, BanDecision] = {}
        ordered_records: list[SutureSpecRecord] = []
        for sku_id in request.sku_ids:
            record = records_by_sku.get(sku_id)
            if record is None:
                raise SutureRecallError(
                    "UNKNOWN_SKU",
                    f"Requisition references unknown SKU {sku_id}.",
                    {"requisition_id": request.requisition_id, "sku_id": sku_id},
                )
            ordered_records.append(record)
            decisions[sku_id] = self._gate.evaluate_one(
                record=record,
                policy=policy,
                check_timestamp=request.check_timestamp,
                department=dept,
            )

        def _builder(grants: tuple[DeptCatalogGrant, ...]) -> EmergencyReceipt:
            verdicts: list[LotAdmissionVerdict] = []
            for record in ordered_records:
                grant = resolve_governing_grant(grants, record.material_family.value)
                verdicts.append(build_lot_verdict(record, decisions[record.sku_id], grant, dept))
            now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            return EmergencyReceipt(
                requisition_id=request.requisition_id,
                department=dept,
                policy_version=policy.version,
                policy_hash=policy.policy_hash,
                check_timestamp=request.check_timestamp,
                emergency_reason=request.emergency_reason,
                verdicts=tuple(verdicts),
                released_skus=tuple(v.sku_id for v in verdicts if v.release_first),
                held_skus=tuple(v.sku_id for v in verdicts if not v.release_first),
                created_at=now_iso,
                idempotent_replay=False,
            )

        receipt, created = self._store.commit_requisition(
            requisition_id=request.requisition_id,
            department=dept,
            policy_version=policy.version,
            policy_hash=policy.policy_hash,
            receipt_builder=_builder,
        )
        if not created:
            return replace(receipt, idempotent_replay=True)
        return receipt
