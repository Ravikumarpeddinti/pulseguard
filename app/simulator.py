"""Realistic microservice traffic generator and Chaos Engineering fault injector."""

from __future__ import annotations

import random
import time
import uuid
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from app.models import FaultType, LogEntryIn, LogLevel, TelemetryIn

SERVICE_CATALOG: Dict[str, Dict[str, object]] = {
    "auth-service": {
        "endpoints": ["/api/v1/login", "/api/v1/token/refresh", "/api/v1/oauth/verify"],
        "base_latency": 38.0,
        "jitter": 11.0,
        "base_cpu": 24.0,
        "base_mem": 42.0,
    },
    "payment-gateway": {
        "endpoints": ["/api/v1/charge", "/api/v1/refund", "/api/v1/webhook/stripe"],
        "base_latency": 72.0,
        "jitter": 18.0,
        "base_cpu": 34.0,
        "base_mem": 51.0,
    },
    "order-api": {
        "endpoints": ["/api/v1/orders", "/api/v1/orders/status", "/api/v1/checkout"],
        "base_latency": 54.0,
        "jitter": 15.0,
        "base_cpu": 31.0,
        "base_mem": 48.0,
    },
    "inventory-sync": {
        "endpoints": ["/api/v1/stock/reserve", "/api/v1/sku/lookup"],
        "base_latency": 45.0,
        "jitter": 12.0,
        "base_cpu": 22.0,
        "base_mem": 39.0,
    },
    "notification-worker": {
        "endpoints": ["/api/v1/notify/email", "/api/v1/notify/push"],
        "base_latency": 61.0,
        "jitter": 16.0,
        "base_cpu": 19.0,
        "base_mem": 36.0,
    },
}


@dataclass
class ActiveFault:
    service: str
    fault_type: FaultType
    expires_at: float


class TrafficSimulator:
    """Generates realistic production telemetry and applies active chaos faults."""

    def __init__(self) -> None:
        self._faults: Dict[str, ActiveFault] = {}

    def inject_fault(
        self, service: str, fault_type: FaultType, duration_seconds: int = 25
    ) -> Dict[str, object]:
        expires_at = time.monotonic() + duration_seconds
        self._faults[service] = ActiveFault(
            service=service, fault_type=fault_type, expires_at=expires_at
        )
        return {
            "service": service,
            "fault_type": fault_type.value,
            "duration_seconds": duration_seconds,
            "status": "ACTIVE",
        }

    def clear_faults(self) -> None:
        self._faults.clear()

    def active_faults(self) -> List[Dict[str, object]]:
        now = time.monotonic()
        expired = [svc for svc, f in self._faults.items() if f.expires_at <= now]
        for svc in expired:
            del self._faults[svc]
        return [
            {
                "service": f.service,
                "fault_type": f.fault_type.value,
                "remaining_seconds": round(max(0.0, f.expires_at - now), 1),
            }
            for f in self._faults.values()
        ]

    def generate_tick(
        self, service_override: Optional[str] = None
    ) -> Tuple[TelemetryIn, Optional[LogEntryIn]]:
        now = time.monotonic()
        service = service_override or random.choice(list(SERVICE_CATALOG.keys()))
        profile = SERVICE_CATALOG.get(service, SERVICE_CATALOG["order-api"])
        endpoints: List[str] = profile["endpoints"]  # type: ignore[assignment]
        endpoint = random.choice(endpoints)

        latency = max(
            8.0,
            random.gauss(float(profile["base_latency"]), float(profile["jitter"])),
        )
        cpu = max(5.0, min(99.0, random.gauss(float(profile["base_cpu"]), 4.5)))
        mem = max(10.0, min(99.0, random.gauss(float(profile["base_mem"]), 3.0)))
        status_code = 200
        log_entry: Optional[LogEntryIn] = None
        trace_id = f"trc-{uuid.uuid4().hex[:10]}"

        fault = self._faults.get(service)
        if fault and fault.expires_at <= now:
            del self._faults[service]
            fault = None

        if fault:
            if fault.fault_type == FaultType.LATENCY_SPIKE:
                latency = random.uniform(720.0, 1450.0)
                cpu = random.uniform(76.0, 89.0)
                log_entry = LogEntryIn(
                    service=service,
                    level=LogLevel.WARN,
                    message=f"Slow request detected on {endpoint} ({latency:.0f}ms) - upstream I/O contention",
                    trace_id=trace_id,
                    metadata={"endpoint": endpoint, "latency_ms": round(latency, 1)},
                )
            elif fault.fault_type == FaultType.ERROR_CASCADE:
                status_code = random.choice([500, 502, 503])
                latency = random.uniform(480.0, 960.0)
                log_entry = LogEntryIn(
                    service=service,
                    level=LogLevel.ERROR,
                    message=f"HTTP {status_code} UpstreamCircuitOpenError on {endpoint} after 3 retries",
                    trace_id=trace_id,
                    metadata={"endpoint": endpoint, "status_code": status_code},
                )
            elif fault.fault_type == FaultType.DB_POOL_EXHAUSTION:
                status_code = random.choice([503, 504, 500])
                latency = random.uniform(950.0, 1850.0)
                cpu = random.uniform(62.0, 78.0)
                log_entry = LogEntryIn(
                    service=service,
                    level=LogLevel.CRITICAL,
                    message=f"PostgreSQL connection pool exhausted (50/50 active) on {endpoint}",
                    trace_id=trace_id,
                    metadata={"pool_used": 50, "pool_max": 50, "endpoint": endpoint},
                )
            elif fault.fault_type == FaultType.MEMORY_PRESSURE:
                mem = random.uniform(90.5, 97.8)
                cpu = random.uniform(82.0, 95.0)
                latency = random.uniform(310.0, 620.0)
                log_entry = LogEntryIn(
                    service=service,
                    level=LogLevel.CRITICAL,
                    message=f"Heap usage critical ({mem:.1f}%) - GC pause overhead exceeded 40%",
                    trace_id=trace_id,
                    metadata={"memory_pct": round(mem, 1), "cpu_pct": round(cpu, 1)},
                )
        else:
            # Rare natural 4xx or INFO log
            roll = random.random()
            if roll < 0.03:
                status_code = 429
                log_entry = LogEntryIn(
                    service=service,
                    level=LogLevel.WARN,
                    message=f"Rate limit threshold reached for client IP on {endpoint}",
                    trace_id=trace_id,
                    metadata={"status_code": 429},
                )
            elif roll < 0.28:
                log_entry = LogEntryIn(
                    service=service,
                    level=LogLevel.INFO,
                    message=f"Handled {endpoint} HTTP 200 in {latency:.1f}ms",
                    trace_id=trace_id,
                    metadata={"latency_ms": round(latency, 1)},
                )

        telemetry = TelemetryIn(
            service=service,
            endpoint=endpoint,
            status_code=status_code,
            latency_ms=round(latency, 2),
            cpu_pct=round(cpu, 2),
            memory_pct=round(mem, 2),
        )
        return telemetry, log_entry
