"""SQLite persistence layer with indexed time-series schema and SQL analytics."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional


class Database:
    """Thread-safe SQLite database wrapper for PulseGuard observability data."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db_path = db_path or os.getenv("PULSEGUARD_DB_PATH", "pulseguard.db")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._conn.cursor()
            cur.executescript(
                """
                PRAGMA journal_mode=WAL;
                PRAGMA synchronous=NORMAL;

                CREATE TABLE IF NOT EXISTS metrics (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    status_code INTEGER NOT NULL,
                    latency_ms REAL NOT NULL,
                    cpu_pct REAL NOT NULL,
                    memory_pct REAL NOT NULL,
                    is_anomaly INTEGER NOT NULL DEFAULT 0,
                    z_score REAL NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_metrics_service_time
                    ON metrics(service, created_at DESC);

                CREATE TABLE IF NOT EXISTS logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service TEXT NOT NULL,
                    level TEXT NOT NULL,
                    message TEXT NOT NULL,
                    trace_id TEXT,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_logs_level_time
                    ON logs(level, created_at DESC);

                CREATE TABLE IF NOT EXISTS incidents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    service TEXT NOT NULL,
                    anomaly_type TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'OPEN',
                    title TEXT NOT NULL,
                    root_cause_hint TEXT NOT NULL,
                    occurrence_count INTEGER NOT NULL DEFAULT 1,
                    resolution_note TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    resolved_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_incidents_status
                    ON incidents(status, updated_at DESC);

                CREATE TABLE IF NOT EXISTS synthetic_checks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    passed INTEGER NOT NULL,
                    observed_latency_ms REAL NOT NULL,
                    observed_status INTEGER NOT NULL,
                    max_latency_ms REAL NOT NULL,
                    detail TEXT NOT NULL,
                    checked_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def insert_metric(
        self,
        service: str,
        endpoint: str,
        status_code: int,
        latency_ms: float,
        cpu_pct: float,
        memory_pct: float,
        is_anomaly: bool,
        z_score: float,
        created_at: str,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO metrics
                    (service, endpoint, status_code, latency_ms, cpu_pct, memory_pct, is_anomaly, z_score, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    service,
                    endpoint,
                    status_code,
                    round(latency_ms, 2),
                    round(cpu_pct, 2),
                    round(memory_pct, 2),
                    1 if is_anomaly else 0,
                    round(z_score, 3),
                    created_at,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def insert_log(
        self,
        service: str,
        level: str,
        message: str,
        trace_id: Optional[str],
        metadata: Dict[str, Any],
        created_at: str,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO logs (service, level, message, trace_id, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (service, level, message, trace_id, json.dumps(metadata), created_at),
            )
            self._conn.commit()
            return int(cur.lastrowid)

    def upsert_incident(
        self,
        fingerprint: str,
        service: str,
        anomaly_type: str,
        severity: str,
        title: str,
        root_cause_hint: str,
    ) -> Dict[str, Any]:
        """Deduplicate active incidents by fingerprint to prevent alert fatigue."""
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT * FROM incidents
                WHERE fingerprint = ? AND status IN ('OPEN', 'ACKNOWLEDGED')
                ORDER BY id DESC LIMIT 1
                """,
                (fingerprint,),
            ).fetchone()

            if existing:
                new_count = int(existing["occurrence_count"]) + 1
                self._conn.execute(
                    """
                    UPDATE incidents
                    SET occurrence_count = ?, severity = ?, root_cause_hint = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_count, severity, root_cause_hint, now, existing["id"]),
                )
                self._conn.commit()
                row = self._conn.execute(
                    "SELECT * FROM incidents WHERE id = ?", (existing["id"],)
                ).fetchone()
                return dict(row)

            cur = self._conn.execute(
                """
                INSERT INTO incidents
                    (fingerprint, service, anomaly_type, severity, status, title, root_cause_hint, occurrence_count, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'OPEN', ?, ?, 1, ?, ?)
                """,
                (fingerprint, service, anomaly_type, severity, title, root_cause_hint, now, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM incidents WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def update_incident(
        self, incident_id: int, status: str, resolution_note: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM incidents WHERE id = ?", (incident_id,)
            ).fetchone()
            if not existing:
                return None
            if status == "RESOLVED":
                resolved_at = existing["resolved_at"] or now
            else:
                resolved_at = None
            self._conn.execute(
                """
                UPDATE incidents
                SET status = ?,
                    resolution_note = COALESCE(?, resolution_note),
                    updated_at = ?,
                    resolved_at = ?
                WHERE id = ?
                """,
                (status, resolution_note, now, resolved_at, incident_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM incidents WHERE id = ?", (incident_id,)
            ).fetchone()
            return dict(row)

    def get_incidents(
        self, status: Optional[str] = None, limit: int = 50
    ) -> List[Dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT * FROM incidents WHERE status = ? ORDER BY updated_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM incidents ORDER BY CASE status WHEN 'OPEN' THEN 0 WHEN 'ACKNOWLEDGED' THEN 1 ELSE 2 END, updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_recent_logs(
        self,
        service: Optional[str] = None,
        level: Optional[str] = None,
        search: Optional[str] = None,
        limit: int = 80,
    ) -> List[Dict[str, Any]]:
        clauses: List[str] = []
        params: List[Any] = []
        if service:
            clauses.append("service = ?")
            params.append(service)
        if level:
            clauses.append("level = ?")
            params.append(level)
        if search:
            clauses.append("(message LIKE ? OR service LIKE ? OR trace_id LIKE ?)")
            like = f"%{search}%"
            params.extend([like, like, like])

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM logs {where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
            result = []
            for r in rows:
                d = dict(r)
                d["metadata"] = json.loads(d.pop("metadata_json", "{}"))
                result.append(d)
            return result

    def get_recent_metrics(
        self, service: Optional[str] = None, limit: int = 120
    ) -> List[Dict[str, Any]]:
        with self._lock:
            if service:
                rows = self._conn.execute(
                    "SELECT * FROM metrics WHERE service = ? ORDER BY id DESC LIMIT ?",
                    (service, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM metrics ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def insert_synthetic_check(
        self,
        service: str,
        endpoint: str,
        passed: bool,
        observed_latency_ms: float,
        observed_status: int,
        max_latency_ms: float,
        detail: str,
    ) -> Dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO synthetic_checks
                    (service, endpoint, passed, observed_latency_ms, observed_status, max_latency_ms, detail, checked_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    service,
                    endpoint,
                    1 if passed else 0,
                    round(observed_latency_ms, 2),
                    observed_status,
                    max_latency_ms,
                    detail,
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM synthetic_checks WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
            return dict(row)

    def get_synthetic_checks(self, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM synthetic_checks ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [dict(r) for r in rows]

    @staticmethod
    def _percentile(sorted_vals: List[float], pct: float) -> float:
        if not sorted_vals:
            return 0.0
        idx = min(len(sorted_vals) - 1, max(0, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
        return round(sorted_vals[idx], 2)

    def get_overview_stats(self, window: int = 200) -> Dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM metrics ORDER BY id DESC LIMIT ?", (window,)
            ).fetchall()
            open_incidents = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM incidents WHERE status IN ('OPEN', 'ACKNOWLEDGED')"
            ).fetchone()["cnt"]
            resolved_rows = self._conn.execute(
                "SELECT created_at, resolved_at FROM incidents WHERE status = 'RESOLVED' AND resolved_at IS NOT NULL"
            ).fetchall()

        total = len(rows)
        if total == 0:
            return {
                "total_requests": 0,
                "active_services": 0,
                "global_p95_ms": 0.0,
                "error_rate_pct": 0.0,
                "open_incidents": int(open_incidents),
                "sla_uptime_pct": 100.0,
                "mttr_seconds": None,
                "services": [],
            }

        latencies = sorted(float(r["latency_ms"]) for r in rows)
        errors = sum(1 for r in rows if int(r["status_code"]) >= 500)
        error_rate = round((errors / total) * 100.0, 2)
        sla_uptime = round(max(0.0, 100.0 - error_rate), 2)

        mttr_vals: List[float] = []
        for rr in resolved_rows:
            try:
                t1 = datetime.fromisoformat(rr["created_at"])
                t2 = datetime.fromisoformat(rr["resolved_at"])
                mttr_vals.append(max(0.0, (t2 - t1).total_seconds()))
            except ValueError:
                pass
        mttr_seconds = round(sum(mttr_vals) / len(mttr_vals), 1) if mttr_vals else None

        by_service: Dict[str, List[sqlite3.Row]] = {}
        for r in rows:
            by_service.setdefault(r["service"], []).append(r)

        services_summary: List[Dict[str, Any]] = []
        for svc, svc_rows in sorted(by_service.items()):
            svc_lats = sorted(float(r["latency_ms"]) for r in svc_rows)
            svc_errs = sum(1 for r in svc_rows if int(r["status_code"]) >= 500)
            svc_err_rate = round((svc_errs / len(svc_rows)) * 100.0, 2)
            p95 = self._percentile(svc_lats, 95)
            avg_cpu = round(sum(float(r["cpu_pct"]) for r in svc_rows) / len(svc_rows), 1)
            avg_mem = round(sum(float(r["memory_pct"]) for r in svc_rows) / len(svc_rows), 1)

            if svc_err_rate >= 10.0 or p95 >= 600.0:
                health = "CRITICAL"
            elif svc_err_rate >= 3.0 or p95 >= 250.0 or avg_mem >= 85.0:
                health = "DEGRADED"
            else:
                health = "HEALTHY"

            services_summary.append(
                {
                    "service": svc,
                    "requests": len(svc_rows),
                    "p50_ms": self._percentile(svc_lats, 50),
                    "p95_ms": p95,
                    "error_rate_pct": svc_err_rate,
                    "cpu_pct": avg_cpu,
                    "memory_pct": avg_mem,
                    "health": health,
                }
            )

        return {
            "total_requests": total,
            "active_services": len(services_summary),
            "global_p95_ms": self._percentile(latencies, 95),
            "error_rate_pct": error_rate,
            "open_incidents": int(open_incidents),
            "sla_uptime_pct": sla_uptime,
            "mttr_seconds": mttr_seconds,
            "services": services_summary,
        }
