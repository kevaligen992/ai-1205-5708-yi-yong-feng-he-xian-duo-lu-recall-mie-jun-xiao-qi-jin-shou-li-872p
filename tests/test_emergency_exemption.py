"""Independent unit tests for M8 emergency_exemption and its cross-module linkages."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path

from surgical_suture_recall.core import ReasonCode
from surgical_suture_recall.emergency_exemption import (
    ADMISSION_ADMITTED,
    ADMISSION_EXEMPTED_RELEASE,
    ADMISSION_HELD,
)
from surgical_suture_recall.pipeline import SutureProcurementPipeline
from surgical_suture_recall.server import create_app

DEPT_BLOCKED_SKU = "SUT-PGLA-40-38RC16-A"  # lot ETO-202608-V19, PLASTIC_SURGERY dept block in policy v2
BI_RECALLED_SKU = "SUT-PGLA-20-12T26-B"  # lot ETO-202609-B14, BI_FAILURE_RECALL
RESIDUAL_SKU = "SUT-PDS-20-12T31-RESIDUAL"  # lot ETO-202610-R02, ETO_RESIDUAL_OVERLIMIT
EXPIRED_SKU = "SUT-PGLA-30-12T22-EXPIRED"  # lot ETO-202410-E01, expired at reference ts
PACKAGING_SKU = "SUT-PGLA-0-12T36-HOLD"  # lot ETO-202609-H09, SEAL_BREACH + hospital hold rule


class TestEmergencyExemption(unittest.TestCase):
    """Tests for emergency release adjudication, grant revocation, and receipt idempotency."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.pipeline = SutureProcurementPipeline(db_path=self.tmp_dir / "emg.sqlite3")
        v2_payload = dict(self.pipeline._policy_events["policy_update_v2"])
        v2_payload["expected_version"] = self.pipeline.active_policy.version
        self.pipeline.publish_policy_payload(v2_payload)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _submit(self, requisition_id: str, department: str, sku_ids: list[str]) -> dict:
        return self.pipeline.submit_emergency_requisition(
            requisition_id=requisition_id,
            department=department,
            sku_ids=sku_ids,
            check_timestamp="2026-10-15T08:00:00Z",
            emergency_reason="急诊开台",
        )

    def _verdict(self, receipt: dict, sku_id: str) -> dict:
        for verdict in receipt["verdicts"]:
            if verdict["sku_id"] == sku_id:
                return verdict
        raise AssertionError(f"SKU {sku_id} missing from receipt verdicts")

    def test_exemption_releases_dept_blocked_lot_with_basis_receipt(self) -> None:
        """Dept-scoped allocation block is waivable by the live single-dept permit."""
        self.pipeline.exemption.grant_dept_catalog("PLASTIC_SURGERY", "PGLA")
        receipt = self.pipeline.submit_emergency_requisition(
            requisition_id="RQ-T01",
            department="PLASTIC_SURGERY",
            query_text="4-0 PGLA 3/8弧 反角针 16mm 可吸收",
            check_timestamp="2026-10-15T08:00:00Z",
            emergency_reason="急诊开台，等不起全院重审",
        )
        verdict = self._verdict(receipt, DEPT_BLOCKED_SKU)
        self.assertEqual(verdict["admission"], ADMISSION_EXEMPTED_RELEASE)
        self.assertTrue(verdict["release_first"])
        self.assertEqual(verdict["primary_code"], ReasonCode.EMERGENCY_EXEMPTED_RELEASE.value)
        self.assertEqual(verdict["grant_epoch"], 1)
        self.assertIn(DEPT_BLOCKED_SKU, receipt["released_skus"])

        dept_bases = [b for b in verdict["bases"] if b["basis_code"] == "DEPT_ALLOCATION_BLOCK"]
        self.assertEqual(len(dept_bases), 1)
        self.assertEqual(dept_bases[0]["source_rule_id"], "RULE-DEPT-PLASTIC-202608")
        self.assertEqual(dept_bases[0]["scope"], "DEPT_SCOPED")
        self.assertTrue(dept_bases[0]["waivable"])
        self.assertTrue(dept_bases[0]["covered_by_grant"])

        admitted = self._verdict(receipt, "SUT-MONO-40-38RC16-A")
        self.assertEqual(admitted["admission"], ADMISSION_ADMITTED)
        self.assertEqual(admitted["primary_code"], ReasonCode.ELIGIBLE_ACTIVE.value)

    def test_intrinsic_and_hospital_wide_sterile_bans_not_waivable(self) -> None:
        """Existing sterile bans stay effective even with an active dept permit."""
        self.pipeline.exemption.grant_dept_catalog("GENERAL_SURGERY", "*")
        receipt = self._submit(
            "RQ-T02",
            "GENERAL_SURGERY",
            [BI_RECALLED_SKU, RESIDUAL_SKU, EXPIRED_SKU],
        )
        self.assertEqual(receipt["released_skus"], [])

        bi = self._verdict(receipt, BI_RECALLED_SKU)
        self.assertEqual(bi["admission"], ADMISSION_HELD)
        self.assertEqual(bi["primary_code"], ReasonCode.BI_FAILURE_RECALL.value)
        # Both the intrinsic hazard and the hospital-wide rule are recorded, none waivable
        scopes = {b["scope"] for b in bi["bases"]}
        self.assertIn("INTRINSIC", scopes)
        self.assertIn("HOSPITAL_WIDE", scopes)
        self.assertTrue(all(not b["waivable"] for b in bi["bases"]))

        residual = self._verdict(receipt, RESIDUAL_SKU)
        self.assertEqual(residual["primary_code"], ReasonCode.ETO_RESIDUAL_OVERLIMIT.value)
        expired = self._verdict(receipt, EXPIRED_SKU)
        self.assertEqual(expired["primary_code"], ReasonCode.LOT_EXPIRED_BOUNDARY.value)

    def test_dept_permit_does_not_cover_all_containment_bases(self) -> None:
        """A lot hit by both a dept block and sterile holds stays held: the permit is partial."""
        v3_payload = dict(self.pipeline._policy_events["policy_update_v3_cross_scope"])
        v3_payload["expected_version"] = self.pipeline.active_policy.version
        self.pipeline.publish_policy_payload(v3_payload)
        self.pipeline.exemption.grant_dept_catalog("ORTHOPEDICS", "PGLA")

        receipt = self._submit("RQ-T03", "ORTHOPEDICS", [PACKAGING_SKU])
        verdict = self._verdict(receipt, PACKAGING_SKU)
        self.assertEqual(verdict["admission"], ADMISSION_HELD)
        self.assertEqual(verdict["primary_code"], ReasonCode.PACKAGING_BREACH_HOLD.value)

        by_code = {(b["source_rule_id"]): b for b in verdict["bases"]}
        dept_basis = by_code["RULE-DEPT-ORTHO-H09"]
        self.assertTrue(dept_basis["waivable"])
        self.assertTrue(dept_basis["covered_by_grant"])
        hospital_basis = by_code["RULE-SEAL-202609-H09"]
        self.assertEqual(hospital_basis["scope"], "HOSPITAL_WIDE")
        self.assertFalse(hospital_basis["waivable"])
        intrinsic_basis = by_code["INTRINSIC-PKG-ETO-202609-H09"]
        self.assertEqual(intrinsic_basis["scope"], "INTRINSIC")
        self.assertFalse(intrinsic_basis["waivable"])

    def test_publish_reports_hospital_dept_cross_scope_overlap(self) -> None:
        """Publishing v3 reports the actual overlapping range of hospital-wide and dept rules."""
        v3_payload = dict(self.pipeline._policy_events["policy_update_v3_cross_scope"])
        v3_payload["expected_version"] = self.pipeline.active_policy.version
        pub_res = self.pipeline.publish_policy_payload(v3_payload)

        cross = pub_res.snapshot.cross_scope_overlaps
        self.assertEqual(len(cross), 1)
        overlap = cross[0]
        self.assertEqual(overlap.hospital_rule_id, "RULE-SEAL-202609-H09")
        self.assertEqual(overlap.dept_rule_id, "RULE-DEPT-ORTHO-H09")
        self.assertEqual(overlap.department, "ORTHOPEDICS")
        self.assertEqual(overlap.shared_lot_no, "ETO-202609-H09")
        self.assertEqual(overlap.shared_material_family, "PGLA")
        self.assertEqual(overlap.overlap_start, "2026-10-01T00:00:00Z")
        self.assertEqual(overlap.overlap_end, "2026-12-01T00:00:00Z")

        # Snapshot persisted to SQLite round-trips the cross-scope report
        fetched = self.pipeline.policy_store.get_active_snapshot()
        self.assertIsNotNone(fetched)
        self.assertEqual(len(fetched.cross_scope_overlaps), 1)
        self.assertEqual(fetched.cross_scope_overlaps[0].dept_rule_id, "RULE-DEPT-ORTHO-H09")

    def test_revoked_grant_blocks_subsequent_release(self) -> None:
        """After revocation, the same lot can no longer ride the old permit."""
        self.pipeline.exemption.grant_dept_catalog("PLASTIC_SURGERY", "PGLA")
        first = self._submit("RQ-T05A", "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
        self.assertEqual(self._verdict(first, DEPT_BLOCKED_SKU)["admission"], ADMISSION_EXEMPTED_RELEASE)

        revoked = self.pipeline.exemption.revoke_dept_catalog("PLASTIC_SURGERY", "PGLA")
        self.assertIsNotNone(revoked)
        self.assertEqual(revoked.status, "REVOKED")

        second = self._submit("RQ-T05B", "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
        verdict = self._verdict(second, DEPT_BLOCKED_SKU)
        self.assertEqual(verdict["admission"], ADMISSION_HELD)
        self.assertEqual(verdict["primary_code"], ReasonCode.DEPT_GRANT_REVOKED.value)
        self.assertEqual(verdict["grant_epoch"], revoked.grant_epoch)
        self.assertTrue(all(not b["covered_by_grant"] for b in verdict["bases"]))

    def test_missing_grant_holds_dept_blocked_lot(self) -> None:
        receipt = self._submit("RQ-T06", "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
        verdict = self._verdict(receipt, DEPT_BLOCKED_SKU)
        self.assertEqual(verdict["admission"], ADMISSION_HELD)
        self.assertEqual(verdict["primary_code"], ReasonCode.DEPT_GRANT_MISSING.value)
        self.assertIsNone(verdict["grant_epoch"])

    def test_specific_grant_overrides_wildcard(self) -> None:
        """A revoked specific grant blocks release even when a wildcard grant is active."""
        self.pipeline.exemption.grant_dept_catalog("PLASTIC_SURGERY", "*")
        self.pipeline.exemption.grant_dept_catalog("PLASTIC_SURGERY", "PGLA")
        self.pipeline.exemption.revoke_dept_catalog("PLASTIC_SURGERY", "PGLA")
        receipt = self._submit("RQ-T07", "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
        verdict = self._verdict(receipt, DEPT_BLOCKED_SKU)
        self.assertEqual(verdict["admission"], ADMISSION_HELD)
        self.assertEqual(verdict["primary_code"], ReasonCode.DEPT_GRANT_REVOKED.value)

    def test_retry_same_requisition_adds_no_new_receipt(self) -> None:
        """Idempotency: retrying a requisition replays the stored receipt exactly."""
        self.pipeline.exemption.grant_dept_catalog("PLASTIC_SURGERY", "PGLA")
        first = self._submit("RQ-T08", "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
        self.assertFalse(first["idempotent_replay"])
        self.assertIsNotNone(first["audit_entry_id"])

        retry = self._submit("RQ-T08", "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
        self.assertTrue(retry["idempotent_replay"])
        self.assertEqual(retry["created_at"], first["created_at"])
        self.assertEqual(retry["verdicts"], first["verdicts"])
        self.assertEqual(self.pipeline.exemption.receipt_count(), 1)

        # Only one EMERGENCY_REQUISITION_RECEIPT audit entry exists for the requisition
        entries = self.pipeline.audit.list_audit_entries(limit=50)
        emg_entries = [
            e for e in entries
            if e["event_kind"] == "EMERGENCY_REQUISITION_RECEIPT"
            and e["payload"].get("requisition_id") == "RQ-T08"
        ]
        self.assertEqual(len(emg_entries), 1)

    def test_concurrent_revoke_blocks_unreleased_requisitions(self) -> None:
        """Serialized grant check: no unreleased requisition ships on the revoked permit."""
        self.pipeline.exemption.grant_dept_catalog("PLASTIC_SURGERY", "PGLA")
        worker_count = 8
        barrier = threading.Barrier(worker_count + 1)
        results: dict[str, object] = {}
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _submitter(idx: int) -> None:
            rid = f"RQ-CONC-{idx:02d}"
            try:
                barrier.wait(timeout=10)
                receipt = self._submit(rid, "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
                with lock:
                    results[rid] = receipt
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        def _revoker() -> None:
            try:
                barrier.wait(timeout=10)
                revoked = self.pipeline.exemption.revoke_dept_catalog("PLASTIC_SURGERY", "PGLA")
                with lock:
                    results["revoked"] = revoked
            except BaseException as exc:  # noqa: BLE001
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_submitter, args=(i,)) for i in range(worker_count)]
        threads.append(threading.Thread(target=_revoker))
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)

        self.assertEqual(errors, [])
        revoked = results["revoked"]
        self.assertEqual(revoked.grant_epoch, 2)
        self.assertEqual(self.pipeline.exemption.receipt_count(), worker_count)

        for idx in range(worker_count):
            receipt = results[f"RQ-CONC-{idx:02d}"]
            verdict = self._verdict(receipt, DEPT_BLOCKED_SKU)
            if verdict["admission"] == ADMISSION_EXEMPTED_RELEASE:
                # Released strictly before the revocation transaction committed
                self.assertLess(verdict["grant_epoch"], revoked.grant_epoch)
            else:
                self.assertEqual(verdict["admission"], ADMISSION_HELD)
                self.assertEqual(verdict["primary_code"], ReasonCode.DEPT_GRANT_REVOKED.value)
                self.assertGreaterEqual(verdict["grant_epoch"], revoked.grant_epoch)

    def test_http_emergency_endpoints(self) -> None:
        app = create_app(db_path=self.tmp_dir / "emg_http.sqlite3")
        v2_payload = dict(app.pipeline._policy_events["policy_update_v2"])
        v2_payload["expected_version"] = app.pipeline.active_policy.version
        st_pub, pub = app.dispatch("POST", "/api/v1/suture/policy/publish", v2_payload)
        self.assertEqual(st_pub, 200)
        self.assertIn("cross_scope_overlaps", pub)

        st_grant, grant_body = app.dispatch(
            "POST", "/api/v1/suture/dept-grant/grant",
            {"department": "PLASTIC_SURGERY", "material_family": "PGLA"},
        )
        self.assertEqual(st_grant, 200)
        self.assertEqual(grant_body["grant"]["status"], "ACTIVE")

        st_req, receipt = app.dispatch(
            "POST", "/api/v1/suture/requisition/emergency",
            {
                "requisition_id": "RQ-HTTP-01",
                "department": "PLASTIC_SURGERY",
                "sku_ids": [DEPT_BLOCKED_SKU],
                "check_timestamp": "2026-10-15T08:00:00Z",
            },
        )
        self.assertEqual(st_req, 200)
        self.assertEqual(receipt["verdicts"][0]["admission"], ADMISSION_EXEMPTED_RELEASE)

        st_replay, replay = app.dispatch(
            "POST", "/api/v1/suture/requisition/emergency",
            {
                "requisition_id": "RQ-HTTP-01",
                "department": "PLASTIC_SURGERY",
                "sku_ids": [DEPT_BLOCKED_SKU],
                "check_timestamp": "2026-10-15T08:00:00Z",
            },
        )
        self.assertEqual(st_replay, 200)
        self.assertTrue(replay["idempotent_replay"])

        st_get, fetched = app.dispatch(
            "GET", "/api/v1/suture/requisition/receipt?requisition_id=RQ-HTTP-01"
        )
        self.assertEqual(st_get, 200)
        self.assertEqual(fetched["requisition_id"], "RQ-HTTP-01")

        st_revoke, revoke_body = app.dispatch(
            "POST", "/api/v1/suture/dept-grant/revoke",
            {"department": "PLASTIC_SURGERY", "material_family": "PGLA"},
        )
        self.assertEqual(st_revoke, 200)
        self.assertEqual(revoke_body["grant"]["status"], "REVOKED")

        st_list, grants = app.dispatch("GET", "/api/v1/suture/dept-grant?department=PLASTIC_SURGERY")
        self.assertEqual(st_list, 200)
        self.assertEqual(len(grants["grants"]), 1)

        st_missing, missing = app.dispatch(
            "GET", "/api/v1/suture/requisition/receipt?requisition_id=RQ-NOPE"
        )
        self.assertEqual(st_missing, 404)
        self.assertEqual(missing["error"], "RECEIPT_NOT_FOUND")

    def test_receipt_persisted_as_single_json_row(self) -> None:
        """The stored receipt row is the canonical receipt; replay adds no row."""
        self.pipeline.exemption.grant_dept_catalog("PLASTIC_SURGERY", "PGLA")
        self._submit("RQ-T12", "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
        self._submit("RQ-T12", "PLASTIC_SURGERY", [DEPT_BLOCKED_SKU])
        with sqlite3.connect(str(self.tmp_dir / "emg.sqlite3")) as conn:
            rows = conn.execute(
                "SELECT receipt_json FROM emergency_receipts WHERE requisition_id = ?",
                ("RQ-T12",),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        stored = json.loads(rows[0][0])
        self.assertFalse(stored["idempotent_replay"])
        self.assertEqual(stored["requisition_id"], "RQ-T12")


if __name__ == "__main__":
    unittest.main()
