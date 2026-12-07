"""Public contracts for emergency exemption requisitions, dept grants, and receipts."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

GRANT_STATUS_ACTIVE = "ACTIVE"
GRANT_STATUS_REVOKED = "REVOKED"
GRANT_WILDCARD_FAMILY = "*"

ADMISSION_ADMITTED = "ADMITTED"
ADMISSION_EXEMPTED_RELEASE = "EXEMPTED_RELEASE"
ADMISSION_HELD = "HELD"


@dataclass(frozen=True)
class DeptCatalogGrant:
    """Department catalog authorization permitting emergency exemption releases."""

    department: str
    material_family: str
    status: str
    grant_epoch: int
    granted_at: str
    revoked_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize grant into a JSON-compatible dict."""
        return {
            "department": self.department,
            "material_family": self.material_family,
            "status": self.status,
            "grant_epoch": self.grant_epoch,
            "granted_at": self.granted_at,
            "revoked_at": self.revoked_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DeptCatalogGrant:
        """Deserialize grant from a dictionary."""
        return cls(
            department=str(raw["department"]),
            material_family=str(raw["material_family"]),
            status=str(raw["status"]),
            grant_epoch=int(raw["grant_epoch"]),
            granted_at=str(raw["granted_at"]),
            revoked_at=str(raw["revoked_at"]) if raw.get("revoked_at") else None,
        )


@dataclass(frozen=True)
class EmergencyRequisitionRequest:
    """Operating-room emergency suture requisition payload."""

    requisition_id: str
    department: str
    sku_ids: tuple[str, ...]
    check_timestamp: str
    emergency_reason: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EmergencyRequisitionRequest:
        """Parse a requisition dictionary payload."""
        return cls(
            requisition_id=str(raw["requisition_id"]),
            department=str(raw["department"]).upper(),
            sku_ids=tuple(str(s) for s in raw.get("sku_ids", ())),
            check_timestamp=str(raw["check_timestamp"]),
            emergency_reason=str(raw.get("emergency_reason", "")),
        )


@dataclass(frozen=True)
class ExemptionBasisVerdict:
    """Per-basis adjudication line on the receipt: waivable and grant coverage flags."""

    basis_code: str
    source_rule_id: str
    scope: str
    waivable: bool
    covered_by_grant: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize basis verdict into a JSON-compatible dict."""
        return {
            "basis_code": self.basis_code,
            "source_rule_id": self.source_rule_id,
            "scope": self.scope,
            "waivable": self.waivable,
            "covered_by_grant": self.covered_by_grant,
            "detail": self.detail,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ExemptionBasisVerdict:
        """Deserialize basis verdict from a dictionary."""
        return cls(
            basis_code=str(raw["basis_code"]),
            source_rule_id=str(raw["source_rule_id"]),
            scope=str(raw["scope"]),
            waivable=bool(raw["waivable"]),
            covered_by_grant=bool(raw["covered_by_grant"]),
            detail=str(raw["detail"]),
        )


@dataclass(frozen=True)
class LotAdmissionVerdict:
    """Per-lot admission result and basis recorded on the emergency receipt."""

    sku_id: str
    lot_no: str
    admission: str
    release_first: bool
    primary_code: str
    bases: tuple[ExemptionBasisVerdict, ...]
    grant_epoch: int | None = None
    grant_material_family: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize lot verdict into a JSON-compatible dict."""
        return {
            "sku_id": self.sku_id,
            "lot_no": self.lot_no,
            "admission": self.admission,
            "release_first": self.release_first,
            "primary_code": self.primary_code,
            "bases": [b.to_dict() for b in self.bases],
            "grant_epoch": self.grant_epoch,
            "grant_material_family": self.grant_material_family,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LotAdmissionVerdict:
        """Deserialize lot verdict from a dictionary."""
        return cls(
            sku_id=str(raw["sku_id"]),
            lot_no=str(raw["lot_no"]),
            admission=str(raw["admission"]),
            release_first=bool(raw["release_first"]),
            primary_code=str(raw["primary_code"]),
            bases=tuple(ExemptionBasisVerdict.from_dict(b) for b in raw.get("bases", ())),
            grant_epoch=int(raw["grant_epoch"]) if raw.get("grant_epoch") is not None else None,
            grant_material_family=(
                str(raw["grant_material_family"]) if raw.get("grant_material_family") else None
            ),
        )


@dataclass(frozen=True)
class EmergencyReceipt:
    """Idempotent emergency requisition receipt with per-lot admission results and bases."""

    requisition_id: str
    department: str
    policy_version: int
    policy_hash: str
    check_timestamp: str
    emergency_reason: str
    verdicts: tuple[LotAdmissionVerdict, ...]
    released_skus: tuple[str, ...]
    held_skus: tuple[str, ...]
    created_at: str
    idempotent_replay: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize receipt into a JSON-compatible dict."""
        return {
            "requisition_id": self.requisition_id,
            "department": self.department,
            "policy_version": self.policy_version,
            "policy_hash": self.policy_hash,
            "check_timestamp": self.check_timestamp,
            "emergency_reason": self.emergency_reason,
            "verdicts": [v.to_dict() for v in self.verdicts],
            "released_skus": list(self.released_skus),
            "held_skus": list(self.held_skus),
            "created_at": self.created_at,
            "idempotent_replay": self.idempotent_replay,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EmergencyReceipt:
        """Deserialize receipt from a dictionary."""
        return cls(
            requisition_id=str(raw["requisition_id"]),
            department=str(raw["department"]),
            policy_version=int(raw["policy_version"]),
            policy_hash=str(raw["policy_hash"]),
            check_timestamp=str(raw["check_timestamp"]),
            emergency_reason=str(raw.get("emergency_reason", "")),
            verdicts=tuple(LotAdmissionVerdict.from_dict(v) for v in raw.get("verdicts", ())),
            released_skus=tuple(str(s) for s in raw.get("released_skus", ())),
            held_skus=tuple(str(s) for s in raw.get("held_skus", ())),
            created_at=str(raw["created_at"]),
            idempotent_replay=bool(raw.get("idempotent_replay", False)),
        )
