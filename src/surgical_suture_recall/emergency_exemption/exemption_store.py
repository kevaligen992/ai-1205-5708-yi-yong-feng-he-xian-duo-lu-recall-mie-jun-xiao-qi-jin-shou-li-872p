"""SQLite WAL storage for dept catalog grants and idempotent emergency receipts."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone

from surgical_suture_recall.core import SterileSQLiteStore
from surgical_suture_recall.emergency_exemption.contracts import (
    GRANT_STATUS_ACTIVE,
    GRANT_STATUS_REVOKED,
    GRANT_WILDCARD_FAMILY,
    DeptCatalogGrant,
    EmergencyReceipt,
)


def _utc_now_iso() -> str:
    """Return current UTC timestamp in canonical ISO-8601 Z form."""
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class EmergencyExemptionStore:
    """Transactional grant ledger and requisition receipt store sharing the SQLite WAL DB."""

    def __init__(self, db_store: SterileSQLiteStore) -> None:
        self._db = db_store

    @staticmethod
    def _row_to_grant(row: object) -> DeptCatalogGrant:
        return DeptCatalogGrant(
            department=str(row["department"]),  # type: ignore[index]
            material_family=str(row["material_family"]),  # type: ignore[index]
            status=str(row["status"]),  # type: ignore[index]
            grant_epoch=int(row["grant_epoch"]),  # type: ignore[index]
            granted_at=str(row["granted_at"]),  # type: ignore[index]
            revoked_at=str(row["revoked_at"]) if row["revoked_at"] else None,  # type: ignore[index]
        )

    def upsert_grant(self, department: str, material_family: str = GRANT_WILDCARD_FAMILY) -> DeptCatalogGrant:
        """Activate a dept catalog grant, bumping its epoch on every (re)issue."""
        dept = department.upper()
        family = (material_family or GRANT_WILDCARD_FAMILY).upper()
        now_iso = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT grant_epoch FROM dept_catalog_grants WHERE department = ? AND material_family = ?",
                    (dept, family),
                ).fetchone()
                epoch = int(row["grant_epoch"]) + 1 if row is not None else 1
                conn.execute(
                    """
                    INSERT INTO dept_catalog_grants (
                        department, material_family, status, grant_epoch, granted_at, revoked_at
                    ) VALUES (?, ?, ?, ?, ?, NULL)
                    ON CONFLICT(department, material_family) DO UPDATE SET
                        status = excluded.status,
                        grant_epoch = excluded.grant_epoch,
                        granted_at = excluded.granted_at,
                        revoked_at = NULL
                    """,
                    (dept, family, GRANT_STATUS_ACTIVE, epoch, now_iso),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return DeptCatalogGrant(
            department=dept,
            material_family=family,
            status=GRANT_STATUS_ACTIVE,
            grant_epoch=epoch,
            granted_at=now_iso,
            revoked_at=None,
        )

    def revoke_grant(self, department: str, material_family: str = GRANT_WILDCARD_FAMILY) -> DeptCatalogGrant | None:
        """Revoke a dept catalog grant inside a serialized writer transaction."""
        dept = department.upper()
        family = (material_family or GRANT_WILDCARD_FAMILY).upper()
        now_iso = _utc_now_iso()
        with self._db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    """
                    SELECT grant_epoch, granted_at, status FROM dept_catalog_grants
                    WHERE department = ? AND material_family = ?
                    """,
                    (dept, family),
                ).fetchone()
                if row is None:
                    conn.execute("COMMIT")
                    return None
                epoch = int(row["grant_epoch"]) + 1
                conn.execute(
                    """
                    UPDATE dept_catalog_grants
                    SET status = ?, grant_epoch = ?, revoked_at = ?
                    WHERE department = ? AND material_family = ?
                    """,
                    (GRANT_STATUS_REVOKED, epoch, now_iso, dept, family),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        return DeptCatalogGrant(
            department=dept,
            material_family=family,
            status=GRANT_STATUS_REVOKED,
            grant_epoch=epoch,
            granted_at=str(row["granted_at"]),
            revoked_at=now_iso,
        )

    def fetch_grants(self, department: str | None = None) -> tuple[DeptCatalogGrant, ...]:
        """Read grants for one department or all departments (non-transactional read)."""
        with self._db.connect() as conn:
            if department is None:
                rows = conn.execute(
                    """
                    SELECT department, material_family, status, grant_epoch, granted_at, revoked_at
                    FROM dept_catalog_grants ORDER BY department, material_family
                    """
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT department, material_family, status, grant_epoch, granted_at, revoked_at
                    FROM dept_catalog_grants WHERE department = ? ORDER BY material_family
                    """,
                    (department.upper(),),
                ).fetchall()
        return tuple(self._row_to_grant(r) for r in rows)

    def load_receipt(self, requisition_id: str) -> EmergencyReceipt | None:
        """Load a stored emergency receipt by requisition id, or None if absent."""
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT receipt_json FROM emergency_receipts WHERE requisition_id = ?",
                (requisition_id,),
            ).fetchone()
        if row is None:
            return None
        return EmergencyReceipt.from_dict(json.loads(str(row["receipt_json"])))

    def count_receipts(self) -> int:
        """Return total number of persisted emergency receipts."""
        with self._db.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM emergency_receipts").fetchone()
        return int(row["n"])

    def commit_requisition(
        self,
        requisition_id: str,
        department: str,
        policy_version: int,
        policy_hash: str,
        receipt_builder: Callable[[tuple[DeptCatalogGrant, ...]], EmergencyReceipt],
    ) -> tuple[EmergencyReceipt, bool]:
        """Atomically re-check idempotency, read live grants, and persist the receipt.

        The grant read and the receipt insert share one ``BEGIN IMMEDIATE`` writer
        transaction, so a concurrent grant revocation is serialized: any requisition
        that has not yet committed observes the revoked state and cannot be released
        on the stale permit. Returns ``(receipt, created)``; when a receipt already
        exists for ``requisition_id`` it is returned unchanged with ``created=False``
        and no new row is written.
        """
        dept = department.upper()
        with self._db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT receipt_json FROM emergency_receipts WHERE requisition_id = ?",
                    (requisition_id,),
                ).fetchone()
                if row is not None:
                    conn.execute("COMMIT")
                    return EmergencyReceipt.from_dict(json.loads(str(row["receipt_json"]))), False

                grant_rows = conn.execute(
                    """
                    SELECT department, material_family, status, grant_epoch, granted_at, revoked_at
                    FROM dept_catalog_grants WHERE department = ?
                    """,
                    (dept,),
                ).fetchall()
                grants = tuple(self._row_to_grant(r) for r in grant_rows)

                receipt = receipt_builder(grants)
                conn.execute(
                    """
                    INSERT INTO emergency_receipts (
                        requisition_id, department, policy_version, policy_hash, receipt_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        receipt.requisition_id,
                        dept,
                        policy_version,
                        policy_hash,
                        json.dumps(receipt.to_dict(), ensure_ascii=False, sort_keys=True),
                        receipt.created_at,
                    ),
                )
                conn.execute("COMMIT")
                return receipt, True
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
