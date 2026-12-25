"""Pydantic v2 data models for telemetry, structured logs, incidents, and chaos injection."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class LogLevel(str, Enum):
    INFO = "INFO"
    WARN = "WARN"
    ERROR = "ERROR"
    CRITICAL = "CRITICAL"


class Severity(str, Enum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    CRITICAL = "CRITICAL"


class IncidentStatus(str, Enum):
    OPEN = "OPEN"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    RESOLVED = "RESOLVED"


class FaultType(str, Enum):
    LATENCY_SPIKE = "latency_spike"
    ERROR_CASCADE = "error_cascade"
    DB_POOL_EXHAUSTION = "db_pool_exhaustion"
    MEMORY_PRESSURE = "memory_pressure"


class TelemetryIn(BaseModel):
    service: str = Field(..., min_length=2, max_length=64, examples=["payment-gateway"])
    endpoint: str = Field(..., min_length=1, max_length=128, examples=["/api/v1/charge"])
    status_code: int = Field(..., ge=100, le=599, examples=[200])
    latency_ms: float = Field(..., ge=0.0, examples=[42.5])
    cpu_pct: float = Field(default=25.0, ge=0.0, le=100.0)
    memory_pct: float = Field(default=40.0, ge=0.0, le=100.0)
    timestamp: Optional[str] = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class LogEntryIn(BaseModel):
    service: str = Field(..., min_length=2, max_length=64)
    level: LogLevel = LogLevel.INFO
    message: str = Field(..., min_length=1, max_length=1000)
    trace_id: Optional[str] = Field(default=None, max_length=64)
    metadata: Dict[str, Any] = Field(default_factory=dict)
    timestamp: Optional[str] = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class ChaosInjectIn(BaseModel):
    service: str = Field(..., min_length=2, max_length=64)
    fault_type: FaultType
    duration_seconds: int = Field(default=25, ge=5, le=120)


class IncidentUpdateIn(BaseModel):
    status: IncidentStatus
    resolution_note: Optional[str] = Field(default=None, max_length=500)


class SyntheticProbeIn(BaseModel):
    service: str = Field(..., min_length=2, max_length=64)
    endpoint: str = Field(..., min_length=1, max_length=128)
    max_latency_ms: float = Field(default=250.0, gt=0)
    expected_status: int = Field(default=200, ge=100, le=599)


class AnomalyResult(BaseModel):
    is_anomaly: bool
    anomaly_type: Optional[str] = None
    severity: Optional[Severity] = None
    z_score: float = 0.0
    baseline_ms: float = 0.0
    summary: Optional[str] = None
    root_cause_hint: Optional[str] = None


class OverviewStats(BaseModel):
    total_requests: int
    active_services: int
    global_p95_ms: float
    error_rate_pct: float
    open_incidents: int
    sla_uptime_pct: float
    mttr_seconds: Optional[float] = None
    services: List[Dict[str, Any]]
    active_faults: List[Dict[str, Any]] = Field(default_factory=list)


class TriageLevel(str, Enum):
    EMERGENCY = "EMERGENCY"
    URGENT_CARE = "URGENT_CARE"
    PRIMARY_CARE = "PRIMARY_CARE"
    HOME_CARE = "HOME_CARE"
    INFO = "INFO"


class PatientContext(BaseModel):
    age_range: Optional[str] = Field(default=None, max_length=32)
    duration: Optional[str] = Field(default=None, max_length=64)
    conditions: Optional[str] = Field(default=None, max_length=250)
    allergies: Optional[str] = Field(default=None, max_length=250)
    current_medications: Optional[str] = Field(default=None, max_length=300)


class MedicareChatMessage(BaseModel):
    role: str = Field(..., pattern="^(user|assistant)$")
    content: str = Field(..., min_length=1, max_length=2000)


class MedicareChatIn(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    patient_context: Optional[PatientContext] = None
    history: List[MedicareChatMessage] = Field(default_factory=list, max_length=20)


class MedicareChatOut(BaseModel):
    reply: str
    triage_level: TriageLevel
    category: str
    provider: str
    is_emergency: bool = False
    otc_and_care_options: List[str] = Field(default_factory=list)
    questions_for_doctor: List[str] = Field(default_factory=list)
    safety_notes: List[str] = Field(default_factory=list)
    disclaimer: str
