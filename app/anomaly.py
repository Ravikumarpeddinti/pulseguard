"""Statistical real-time anomaly detection (EWMA + Rolling Z-Score) and root-cause triage."""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field
from typing import Deque, Dict

from app.models import AnomalyResult, Severity, TelemetryIn


@dataclass
class ServiceWindow:
    latencies: Deque[float] = field(default_factory=lambda: deque(maxlen=40))
    statuses: Deque[int] = field(default_factory=lambda: deque(maxlen=25))
    ewma_latency: float = 0.0
    initialized: bool = False


class AnomalyDetector:
    """Detects latency spikes, 5xx cascades, and resource exhaustion per microservice."""

    def __init__(
        self,
        z_threshold: float = 2.8,
        ewma_alpha: float = 0.2,
        min_samples: int = 8,
    ) -> None:
        self.z_threshold = z_threshold
        self.ewma_alpha = ewma_alpha
        self.min_samples = min_samples
        self._windows: Dict[str, ServiceWindow] = {}

    def _get_window(self, service: str) -> ServiceWindow:
        if service not in self._windows:
            self._windows[service] = ServiceWindow()
        return self._windows[service]

    def evaluate(self, event: TelemetryIn) -> AnomalyResult:
        win = self._get_window(event.service)
        win.statuses.append(event.status_code)

        # Compute baseline statistics from prior clean samples before updating window
        baseline_mean = 0.0
        z_score = 0.0
        if len(win.latencies) >= self.min_samples:
            baseline_mean = sum(win.latencies) / len(win.latencies)
            variance = sum((x - baseline_mean) ** 2 for x in win.latencies) / len(win.latencies)
            std_dev = max(math.sqrt(variance), 5.0)
            z_score = (event.latency_ms - baseline_mean) / std_dev
        elif win.initialized:
            baseline_mean = win.ewma_latency

        # 1. Check for 5xx error cascade / SLA breach
        recent_errors = sum(1 for s in win.statuses if s >= 500)
        error_rate = (recent_errors / len(win.statuses)) * 100.0
        if event.status_code >= 500 and (error_rate >= 15.0 or recent_errors >= 3):
            severity = Severity.CRITICAL if error_rate >= 30.0 else Severity.HIGH
            hint = self._correlate_root_cause(event, "ERROR_CASCADE", baseline_mean)
            return AnomalyResult(
                is_anomaly=True,
                anomaly_type="ERROR_CASCADE",
                severity=severity,
                z_score=round(z_score, 2),
                baseline_ms=round(baseline_mean, 2),
                summary=f"{event.service} 5xx error rate surged to {error_rate:.1f}% on {event.endpoint}",
                root_cause_hint=hint,
            )

        # 2. Check for memory / CPU saturation
        if event.memory_pct >= 88.0 or event.cpu_pct >= 92.0:
            severity = Severity.CRITICAL if event.memory_pct >= 93.0 else Severity.HIGH
            hint = self._correlate_root_cause(event, "RESOURCE_EXHAUSTION", baseline_mean)
            return AnomalyResult(
                is_anomaly=True,
                anomaly_type="RESOURCE_EXHAUSTION",
                severity=severity,
                z_score=round(z_score, 2),
                baseline_ms=round(baseline_mean, 2),
                summary=(
                    f"{event.service} resource saturation detected "
                    f"(MEM {event.memory_pct:.1f}%, CPU {event.cpu_pct:.1f}%)"
                ),
                root_cause_hint=hint,
            )

        # 3. Check for statistical latency anomaly (Z-score or hard SLA breach)
        is_stat_spike = (
            len(win.latencies) >= self.min_samples
            and z_score >= self.z_threshold
            and event.latency_ms >= max(180.0, baseline_mean * 2.2)
        )
        is_hard_breach = event.latency_ms >= 650.0

        if is_stat_spike or is_hard_breach:
            severity = Severity.CRITICAL if event.latency_ms >= 800.0 else Severity.HIGH
            hint = self._correlate_root_cause(event, "LATENCY_SPIKE", baseline_mean)
            return AnomalyResult(
                is_anomaly=True,
                anomaly_type="LATENCY_SPIKE",
                severity=severity,
                z_score=round(z_score, 2),
                baseline_ms=round(baseline_mean, 2),
                summary=(
                    f"{event.service} latency spiked to {event.latency_ms:.0f}ms "
                    f"(baseline {baseline_mean:.0f}ms, Z={z_score:.2f})"
                ),
                root_cause_hint=hint,
            )

        # Only update healthy baseline window with non-anomalous, non-5xx latency points
        if event.status_code < 500:
            win.latencies.append(event.latency_ms)
            if not win.initialized:
                win.ewma_latency = event.latency_ms
                win.initialized = True
            else:
                win.ewma_latency = (
                    self.ewma_alpha * event.latency_ms
                    + (1.0 - self.ewma_alpha) * win.ewma_latency
                )

        return AnomalyResult(
            is_anomaly=False,
            z_score=round(z_score, 2),
            baseline_ms=round(baseline_mean, 2),
        )

    @staticmethod
    def _correlate_root_cause(
        event: TelemetryIn, anomaly_type: str, baseline_ms: float
    ) -> str:
        if anomaly_type == "ERROR_CASCADE":
            if event.latency_ms > 500:
                return (
                    f"Downstream timeout cascade on {event.endpoint} "
                    f"(HTTP {event.status_code} + {event.latency_ms:.0f}ms latency). "
                    "Inspect DB connection pool, circuit breaker state, and upstream retry storms."
                )
            return (
                f"Elevated HTTP {event.status_code} failures on {event.endpoint}. "
                "Check recent deployment diff, invalid payload schema, or upstream auth token expiry."
            )
        if anomaly_type == "RESOURCE_EXHAUSTION":
            return (
                f"Container memory at {event.memory_pct:.1f}% and CPU at {event.cpu_pct:.1f}%. "
                "Likely unbounded cache growth, unclosed file/socket handles, or GC thrashing."
            )
        if event.cpu_pct > 75.0:
            return (
                f"Latency jumped {event.latency_ms:.0f}ms vs {baseline_ms:.0f}ms baseline "
                f"alongside high CPU ({event.cpu_pct:.1f}%). Suspect N+1 query or hot-loop serialization."
            )
        return (
            f"Latency jumped {event.latency_ms:.0f}ms vs {baseline_ms:.0f}ms baseline "
            "with normal CPU. Suspect slow SQL query lock contention or external API I/O wait."
        )
