"""PulseGuard FastAPI application: telemetry ingestion, anomaly detection, SSE streaming & dashboard."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse

from app.anomaly import AnomalyDetector
from app.database import Database
from app.medicare import get_provider_status, handle_medicare_chat
from app.models import (
    ChaosInjectIn,
    IncidentStatus,
    IncidentUpdateIn,
    LogEntryIn,
    LogLevel,
    MedicareChatIn,
    MedicareChatOut,
    OverviewStats,
    SyntheticProbeIn,
    TelemetryIn,
)
from app.simulator import SERVICE_CATALOG, TrafficSimulator

STATIC_DIR = Path(__file__).resolve().parent / "static"


class PulseGuardEngine:
    """Coordinates persistence, anomaly detection, chaos simulation, and SSE subscribers."""

    def __init__(self, db_path: Optional[str] = None) -> None:
        self.db = Database(db_path=db_path)
        self.detector = AnomalyDetector()
        self.simulator = TrafficSimulator()
        self.subscribers: List[asyncio.Queue[str]] = []

    def _broadcast(self, event_type: str, payload: Dict[str, Any]) -> None:
        message = f"event: {event_type}\ndata: {json.dumps(payload)}\n\n"
        stale: List[asyncio.Queue[str]] = []
        for q in self.subscribers:
            try:
                q.put_nowait(message)
            except asyncio.QueueFull:
                stale.append(q)
        for q in stale:
            with suppress(ValueError):
                self.subscribers.remove(q)

    def ingest_telemetry(self, event: TelemetryIn) -> Dict[str, Any]:
        ts = event.timestamp or datetime.now(timezone.utc).isoformat()
        anomaly = self.detector.evaluate(event)
        metric_id = self.db.insert_metric(
            service=event.service,
            endpoint=event.endpoint,
            status_code=event.status_code,
            latency_ms=event.latency_ms,
            cpu_pct=event.cpu_pct,
            memory_pct=event.memory_pct,
            is_anomaly=anomaly.is_anomaly,
            z_score=anomaly.z_score,
            created_at=ts,
        )

        incident: Optional[Dict[str, Any]] = None
        if anomaly.is_anomaly and anomaly.anomaly_type and anomaly.severity:
            fingerprint = f"{event.service}:{anomaly.anomaly_type}"
            incident = self.db.upsert_incident(
                fingerprint=fingerprint,
                service=event.service,
                anomaly_type=anomaly.anomaly_type,
                severity=anomaly.severity.value,
                title=anomaly.summary or f"{event.service} {anomaly.anomaly_type}",
                root_cause_hint=anomaly.root_cause_hint or "Investigate recent service logs.",
            )
            self._broadcast("incident", incident)

        metric_payload = {
            "id": metric_id,
            "service": event.service,
            "endpoint": event.endpoint,
            "status_code": event.status_code,
            "latency_ms": event.latency_ms,
            "cpu_pct": event.cpu_pct,
            "memory_pct": event.memory_pct,
            "is_anomaly": anomaly.is_anomaly,
            "z_score": anomaly.z_score,
            "created_at": ts,
        }
        self._broadcast("metric", metric_payload)
        return {
            "metric_id": metric_id,
            "anomaly": anomaly.model_dump(),
            "incident": incident,
        }

    def ingest_log(self, entry: LogEntryIn) -> Dict[str, Any]:
        ts = entry.timestamp or datetime.now(timezone.utc).isoformat()
        log_id = self.db.insert_log(
            service=entry.service,
            level=entry.level.value,
            message=entry.message,
            trace_id=entry.trace_id,
            metadata=entry.metadata,
            created_at=ts,
        )
        payload = {
            "id": log_id,
            "service": entry.service,
            "level": entry.level.value,
            "message": entry.message,
            "trace_id": entry.trace_id,
            "metadata": entry.metadata,
            "created_at": ts,
        }
        self._broadcast("log", payload)
        return payload

    def seed_initial_baseline(self) -> None:
        """Warm up each microservice's rolling baseline so charts and Z-scores are live on boot."""
        if self.db.get_overview_stats(window=10)["total_requests"] > 0:
            return
        for svc in SERVICE_CATALOG:
            for _ in range(10):
                telemetry, log_entry = self.simulator.generate_tick(service_override=svc)
                self.ingest_telemetry(telemetry)
                if log_entry:
                    self.ingest_log(log_entry)


def create_app(
    db_path: Optional[str] = None, enable_simulator: Optional[bool] = None
) -> FastAPI:
    engine = PulseGuardEngine(db_path=db_path)
    sim_enabled = (
        enable_simulator
        if enable_simulator is not None
        else os.getenv("PULSEGUARD_SIMULATOR", "true").lower() == "true"
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        stop_event = asyncio.Event()
        task: Optional[asyncio.Task[None]] = None

        async def _background_traffic() -> None:
            engine.seed_initial_baseline()
            while not stop_event.is_set():
                telemetry, log_entry = engine.simulator.generate_tick()
                engine.ingest_telemetry(telemetry)
                if log_entry:
                    engine.ingest_log(log_entry)
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(stop_event.wait(), timeout=1.2)

        if sim_enabled:
            task = asyncio.create_task(_background_traffic())

        yield

        stop_event.set()
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        engine.db.close()

    app = FastAPI(
        title="PulseGuard — Real-Time Observability & Incident Triage Engine",
        description=(
            "Production-grade API telemetry ingestion, EWMA/Z-Score statistical anomaly "
            "detection, chaos fault injection, synthetic QA probes, and incident triage."
        ),
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.engine = engine

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    async def dashboard() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/medicare", response_class=HTMLResponse, include_in_schema=False)
    async def medicare_page() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/manifest.json", include_in_schema=False)
    async def pwa_manifest() -> FileResponse:
        return FileResponse(STATIC_DIR / "manifest.json", media_type="application/manifest+json")

    @app.get("/sw.js", include_in_schema=False)
    async def pwa_service_worker() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript",
            headers={"Cache-Control": "no-cache"},
        )

    @app.get("/icon.svg", include_in_schema=False)
    async def pwa_icon_svg() -> FileResponse:
        return FileResponse(STATIC_DIR / "icon.svg", media_type="image/svg+xml")

    @app.get("/icon-192.png", include_in_schema=False)
    async def pwa_icon_192() -> FileResponse:
        return FileResponse(STATIC_DIR / "icon-192.png", media_type="image/png")

    @app.get("/icon-512.png", include_in_schema=False)
    async def pwa_icon_512() -> FileResponse:
        return FileResponse(STATIC_DIR / "icon-512.png", media_type="image/png")

    @app.get("/api/v1/medicare/status")
    async def medicare_status() -> Dict[str, Any]:
        return get_provider_status()

    @app.post("/api/v1/medicare/chat", response_model=MedicareChatOut)
    async def medicare_chat(payload: MedicareChatIn) -> MedicareChatOut:
        return await handle_medicare_chat(payload)

    @app.get("/health")
    async def healthcheck() -> Dict[str, Any]:
        return {
            "status": "ok",
            "service": "pulseguard",
            "version": "1.0.0",
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    @app.post("/api/v1/telemetry/ingest", status_code=201)
    async def ingest_telemetry(payload: TelemetryIn) -> Dict[str, Any]:
        return engine.ingest_telemetry(payload)

    @app.post("/api/v1/logs/ingest", status_code=201)
    async def ingest_log(payload: LogEntryIn) -> Dict[str, Any]:
        return engine.ingest_log(payload)

    @app.get("/api/v1/overview", response_model=OverviewStats)
    async def overview(window: int = Query(default=200, ge=10, le=2000)) -> Dict[str, Any]:
        stats = engine.db.get_overview_stats(window=window)
        stats["active_faults"] = engine.simulator.active_faults()
        return stats

    @app.get("/api/v1/services")
    async def list_services(window: int = Query(default=200, ge=10, le=2000)) -> Dict[str, Any]:
        stats = engine.db.get_overview_stats(window=window)
        return {"services": stats["services"]}

    @app.get("/api/v1/metrics")
    async def list_metrics(
        service: Optional[str] = None,
        limit: int = Query(default=90, ge=1, le=500),
    ) -> List[Dict[str, Any]]:
        return engine.db.get_recent_metrics(service=service, limit=limit)

    @app.get("/api/v1/logs")
    async def list_logs(
        service: Optional[str] = None,
        level: Optional[LogLevel] = None,
        search: Optional[str] = None,
        limit: int = Query(default=80, ge=1, le=300),
    ) -> List[Dict[str, Any]]:
        return engine.db.get_recent_logs(
            service=service,
            level=level.value if level else None,
            search=search,
            limit=limit,
        )

    @app.get("/api/v1/incidents")
    async def list_incidents(
        status: Optional[IncidentStatus] = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> List[Dict[str, Any]]:
        return engine.db.get_incidents(
            status=status.value if status else None, limit=limit
        )

    @app.patch("/api/v1/incidents/{incident_id}")
    async def update_incident(
        incident_id: int, payload: IncidentUpdateIn
    ) -> Dict[str, Any]:
        updated = engine.db.update_incident(
            incident_id=incident_id,
            status=payload.status.value,
            resolution_note=payload.resolution_note,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="Incident not found")
        engine._broadcast("incident", updated)
        return updated

    @app.get("/api/v1/incidents/export.csv")
    async def export_incidents_csv() -> StreamingResponse:
        rows = engine.db.get_incidents(limit=500)
        buf = io.StringIO()
        fieldnames = [
            "id",
            "service",
            "anomaly_type",
            "severity",
            "status",
            "title",
            "root_cause_hint",
            "occurrence_count",
            "resolution_note",
            "created_at",
            "resolved_at",
        ]
        writer = csv.DictWriter(buf, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow({k: r.get(k, "") for k in fieldnames})
        buf.seek(0)
        return StreamingResponse(
            iter([buf.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": "attachment; filename=pulseguard_incidents.csv"},
        )

    @app.post("/api/v1/chaos/inject", status_code=201)
    async def inject_chaos(payload: ChaosInjectIn) -> Dict[str, Any]:
        fault = engine.simulator.inject_fault(
            service=payload.service,
            fault_type=payload.fault_type,
            duration_seconds=payload.duration_seconds,
        )
        engine.ingest_log(
            LogEntryIn(
                service=payload.service,
                level=LogLevel.WARN,
                message=f"Chaos fault injected: {payload.fault_type.value} ({payload.duration_seconds}s)",
                metadata=fault,
            )
        )
        # Immediately emit 3 faulty ticks so the user sees detection within 1 second
        for _ in range(3):
            t, lg = engine.simulator.generate_tick(service_override=payload.service)
            engine.ingest_telemetry(t)
            if lg:
                engine.ingest_log(lg)
        return fault

    @app.post("/api/v1/chaos/clear")
    async def clear_chaos() -> Dict[str, str]:
        engine.simulator.clear_faults()
        return {"status": "cleared"}

    @app.post("/api/v1/synthetic/run", status_code=201)
    async def run_synthetic_probe(payload: SyntheticProbeIn) -> Dict[str, Any]:
        """Run an automated QA/SLA validation probe against a target microservice."""
        telemetry, _ = engine.simulator.generate_tick(service_override=payload.service)
        status_ok = telemetry.status_code == payload.expected_status
        latency_ok = telemetry.latency_ms <= payload.max_latency_ms
        passed = status_ok and latency_ok
        detail = (
            f"PASS: HTTP {telemetry.status_code} in {telemetry.latency_ms:.1f}ms"
            if passed
            else f"FAIL: expected HTTP {payload.expected_status} <= {payload.max_latency_ms:.0f}ms, "
            f"got HTTP {telemetry.status_code} in {telemetry.latency_ms:.1f}ms"
        )
        return engine.db.insert_synthetic_check(
            service=payload.service,
            endpoint=payload.endpoint,
            passed=passed,
            observed_latency_ms=telemetry.latency_ms,
            observed_status=telemetry.status_code,
            max_latency_ms=payload.max_latency_ms,
            detail=detail,
        )

    @app.get("/api/v1/synthetic")
    async def list_synthetic_probes(limit: int = Query(default=15, ge=1, le=100)) -> List[Dict[str, Any]]:
        return engine.db.get_synthetic_checks(limit=limit)

    @app.get("/api/v1/stream")
    async def sse_stream() -> StreamingResponse:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        engine.subscribers.append(queue)

        async def event_generator() -> AsyncGenerator[str, None]:
            try:
                yield f"event: connected\ndata: {json.dumps({'status': 'live'})}\n\n"
                while True:
                    try:
                        msg = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield msg
                    except asyncio.TimeoutError:
                        yield ": heartbeat\n\n"
            finally:
                with suppress(ValueError):
                    engine.subscribers.remove(queue)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    return app


app = create_app()
