"""SQLite WAL transactional policy versioning, optimistic locking, and overlap detection."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from surgical_suture_recall.core import (
    InvalidIntervalError,
    StaleVersionError,
    SterileSQLiteStore,
    atomic_write_json,
    compute_sha256_json,
    parse_utc_timestamp,
)
from surgical_suture_recall.sterile_policy_store.contracts import (
    CrossScopeOverlap,
    EtORecallRule,
    PolicyPublishRequest,
    SterilePolicySnapshot,
    WindowOverlapWarning,
)


def detect_rule_window_overlaps(rules: tuple[EtORecallRule, ...]) -> tuple[WindowOverlapWarning, ...]:
    """Validate half-open [effective_from, effective_to) intervals and flag scope overlaps."""
    parsed_windows: list[tuple[EtORecallRule, datetime, datetime, str]] = []
    for rule in rules:
        start_dt = parse_utc_timestamp(rule.effective_from)
        end_dt = parse_utc_timestamp(rule.effective_to)
        if end_dt <= start_dt:
            raise InvalidIntervalError(rule.effective_from, rule.effective_to, f"rule={rule.rule_id}")
        scope_key = f"{rule.lot_no or '*'}|{rule.material_family or '*'}|{rule.department or '*'}"
        parsed_windows.append((rule, start_dt, end_dt, scope_key))

    warnings: list[WindowOverlapWarning] = []
    by_scope: dict[str, list[tuple[EtORecallRule, datetime, datetime]]] = {}
    for rule, start_dt, end_dt, scope_key in parsed_windows:
        by_scope.setdefault(scope_key, []).append((rule, start_dt, end_dt))

    for scope_key, group in sorted(by_scope.items()):
        ordered = sorted(group, key=lambda item: (item[1], item[2], item[0].rule_id))
        for i in range(len(ordered)):
            r1, s1, e1 = ordered[i]
            for j in range(i + 1, len(ordered)):
                r2, s2, e2 = ordered[j]
                if s2 >= e1:
                    break
                ov_start = max(s1, s2)
                ov_end = min(e1, e2)
                if ov_start < ov_end:
                    warnings.append(
                        WindowOverlapWarning(
                            rule_a=r1.rule_id,
                            rule_b=r2.rule_id,
                            scope_key=scope_key,
                            overlap_start=ov_start.isoformat().replace("+00:00", "Z"),
                            overlap_end=ov_end.isoformat().replace("+00:00", "Z"),
                        )
                    )
    return tuple(warnings)


def detect_cross_scope_overlaps(rules: tuple[EtORecallRule, ...]) -> tuple[CrossScopeOverlap, ...]:
    """Report actual overlapping ranges between hospital-wide and single-department rules.

    A hospital-wide rule (``department is None``) and a dept-scoped rule overlap when
    their lot/material scopes are compatible (equal or either side unrestricted) and
    their half-open [effective_from, effective_to) windows intersect.
    """
    hospital_wide = [r for r in rules if r.department is None]
    dept_scoped = [r for r in rules if r.department is not None]

    findings: list[CrossScopeOverlap] = []
    for h_rule in hospital_wide:
        h_start = parse_utc_timestamp(h_rule.effective_from)
        h_end = parse_utc_timestamp(h_rule.effective_to)
        for d_rule in dept_scoped:
            if h_rule.lot_no is not None and d_rule.lot_no is not None and h_rule.lot_no != d_rule.lot_no:
                continue
            if (
                h_rule.material_family is not None
                and d_rule.material_family is not None
                and h_rule.material_family != d_rule.material_family
            ):
                continue
            d_start = parse_utc_timestamp(d_rule.effective_from)
            d_end = parse_utc_timestamp(d_rule.effective_to)
            ov_start = max(h_start, d_start)
            ov_end = min(h_end, d_end)
            if ov_start < ov_end:
                findings.append(
                    CrossScopeOverlap(
                        hospital_rule_id=h_rule.rule_id,
                        dept_rule_id=d_rule.rule_id,
                        department=d_rule.department or "",
                        shared_lot_no=h_rule.lot_no or d_rule.lot_no,
                        shared_material_family=h_rule.material_family or d_rule.material_family,
                        overlap_start=ov_start.isoformat().replace("+00:00", "Z"),
                        overlap_end=ov_end.isoformat().replace("+00:00", "Z"),
                    )
                )
    return tuple(sorted(findings, key=lambda o: (o.hospital_rule_id, o.dept_rule_id, o.department)))


def compute_policy_hash(request: PolicyPublishRequest) -> str:
    """Compute canonical SHA-256 digest over policy thresholds and sorted active rules."""
    sorted_rules = sorted((r.to_dict() for r in request.rules), key=lambda d: d["rule_id"])
    canonical = {
        "policy_id": request.policy_id,
        "max_eto_residual_ppm": round(request.max_eto_residual_ppm, 6),
        "default_shelf_life_days": request.default_shelf_life_days,
        "rules": sorted_rules,
    }
    return compute_sha256_json(canonical)[:24]


class SterilePolicyWALRepository:
    """Handles SQLite WAL optimistic version commits and atomic snapshot export."""

    def __init__(self, db_store: SterileSQLiteStore, snapshot_dir: Path | None = None) -> None:
        self._db = db_store
        self._snapshot_dir = snapshot_dir or db_store.db_path.parent

    def commit_policy(self, request: PolicyPublishRequest) -> tuple[SterilePolicySnapshot, str]:
        """Atomically verify expected_version and commit next policy version in SQLite WAL."""
        overlaps = detect_rule_window_overlaps(request.rules)
        cross_scope_overlaps = detect_cross_scope_overlaps(request.rules)
        policy_hash = compute_policy_hash(request)
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

        with self._db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT version FROM policy_versions WHERE policy_id = ?",
                    (request.policy_id,),
                ).fetchone()
                current_version = int(row["version"]) if row is not None else 0
                if request.expected_version != current_version:
                    conn.execute("ROLLBACK")
                    raise StaleVersionError(
                        expected_version=request.expected_version,
                        actual_version=current_version,
                        policy_id=request.policy_id,
                    )

                next_version = current_version + 1
                snapshot = SterilePolicySnapshot(
                    policy_id=request.policy_id,
                    version=next_version,
                    policy_hash=policy_hash,
                    max_eto_residual_ppm=request.max_eto_residual_ppm,
                    default_shelf_life_days=request.default_shelf_life_days,
                    rules=tuple(sorted(request.rules, key=lambda r: (-r.priority, r.rule_id))),
                    overlaps=overlaps,
                    cross_scope_overlaps=cross_scope_overlaps,
                    updated_at=now_iso,
                )
                snapshot_json = json.dumps(snapshot.to_dict(), ensure_ascii=False, sort_keys=True)
                conn.execute(
                    """
                    INSERT INTO policy_versions (
                        policy_id, version, policy_hash, max_eto_residual_ppm,
                        default_shelf_life_days, overlap_count, snapshot_json, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(policy_id) DO UPDATE SET
                        version = excluded.version,
                        policy_hash = excluded.policy_hash,
                        max_eto_residual_ppm = excluded.max_eto_residual_ppm,
                        default_shelf_life_days = excluded.default_shelf_life_days,
                        overlap_count = excluded.overlap_count,
                        snapshot_json = excluded.snapshot_json,
                        updated_at = excluded.updated_at
                    """,
                    (
                        snapshot.policy_id,
                        snapshot.version,
                        snapshot.policy_hash,
                        snapshot.max_eto_residual_ppm,
                        snapshot.default_shelf_life_days,
                        len(overlaps),
                        snapshot_json,
                        now_iso,
                    ),
                )
                for rule in snapshot.rules:
                    conn.execute(
                        """
                        INSERT INTO ban_rules (
                            policy_id, version, rule_id, rule_type, priority,
                            lot_no, material_family, department,
                            effective_from, effective_to, action, reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            snapshot.policy_id,
                            snapshot.version,
                            rule.rule_id,
                            rule.rule_type,
                            rule.priority,
                            rule.lot_no,
                            rule.material_family,
                            rule.department,
                            rule.effective_from,
                            rule.effective_to,
                            rule.action,
                            rule.reason,
                        ),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

        snapshot_path = atomic_write_json(
            self._snapshot_dir / f"{request.policy_id}_v{snapshot.version}.json",
            snapshot.to_dict(),
        )
        return snapshot, str(snapshot_path)

    def record_invalidation_logs(
        self,
        policy_id: str,
        version: int,
        policy_hash: str,
        invalidated_modules: dict[str, int],
    ) -> None:
        """Persist per-module cache invalidation counts to SQLite WAL."""
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        with self._db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for mod_name, evicted in sorted(invalidated_modules.items()):
                    conn.execute(
                        """
                        INSERT INTO cache_invalidation_log (
                            policy_id, policy_version, policy_hash, target_module, evicted_entries, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (policy_id, version, policy_hash, mod_name, evicted, now_iso),
                    )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def fetch_active_snapshot(self, policy_id: str) -> SterilePolicySnapshot | None:
        """Read current active policy snapshot from SQLite."""
        with self._db.connect() as conn:
            row = conn.execute(
                "SELECT snapshot_json FROM policy_versions WHERE policy_id = ?",
                (policy_id,),
            ).fetchone()
        if row is None:
            return None
        raw = json.loads(str(row["snapshot_json"]))
        rules = tuple(EtORecallRule.from_dict(r) for r in raw.get("rules", []))
        overlaps = tuple(
            WindowOverlapWarning(
                rule_a=o["rule_a"],
                rule_b=o["rule_b"],
                scope_key=o["scope_key"],
                overlap_start=o["overlap_start"],
                overlap_end=o["overlap_end"],
            )
            for o in raw.get("overlaps", [])
        )
        cross_scope_overlaps = tuple(
            CrossScopeOverlap(
                hospital_rule_id=o["hospital_rule_id"],
                dept_rule_id=o["dept_rule_id"],
                department=o["department"],
                shared_lot_no=o.get("shared_lot_no"),
                shared_material_family=o.get("shared_material_family"),
                overlap_start=o["overlap_start"],
                overlap_end=o["overlap_end"],
            )
            for o in raw.get("cross_scope_overlaps", [])
        )
        return SterilePolicySnapshot(
            policy_id=raw["policy_id"],
            version=int(raw["version"]),
            policy_hash=raw["policy_hash"],
            max_eto_residual_ppm=float(raw["max_eto_residual_ppm"]),
            default_shelf_life_days=int(raw["default_shelf_life_days"]),
            rules=rules,
            overlaps=overlaps,
            cross_scope_overlaps=cross_scope_overlaps,
            updated_at=raw.get("updated_at", ""),
        )
