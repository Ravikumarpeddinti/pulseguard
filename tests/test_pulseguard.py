"""Unit and integration test suite for PulseGuard."""

from __future__ import annotations

import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from app.anomaly import AnomalyDetector
from app.main import create_app
from app.models import TelemetryIn


class TestAnomalyDetector(unittest.TestCase):
    def test_detects_statistical_latency_spike_after_baseline(self) -> None:
        detector = AnomalyDetector(z_threshold=2.8, min_samples=8)
        for ms in [42, 45, 40, 44, 43, 41, 46, 42, 44, 43]:
            res = detector.evaluate(
                TelemetryIn(
                    service="payment-gateway",
                    endpoint="/api/v1/charge",
                    status_code=200,
                    latency_ms=float(ms),
                )
            )
            self.assertFalse(res.is_anomaly)

        spike = detector.evaluate(
            TelemetryIn(
                service="payment-gateway",
                endpoint="/api/v1/charge",
                status_code=200,
                latency_ms=920.0,
                cpu_pct=84.0,
            )
        )
        self.assertTrue(spike.is_anomaly)
        self.assertEqual(spike.anomaly_type, "LATENCY_SPIKE")
        self.assertGreater(spike.z_score, 2.8)
        self.assertIn("N+1 query", spike.root_cause_hint or "")

    def test_detects_5xx_error_cascade(self) -> None:
        detector = AnomalyDetector()
        last_res = None
        for _ in range(4):
            last_res = detector.evaluate(
                TelemetryIn(
                    service="order-api",
                    endpoint="/api/v1/checkout",
                    status_code=503,
                    latency_ms=610.0,
                )
            )
        self.assertIsNotNone(last_res)
        assert last_res is not None
        self.assertTrue(last_res.is_anomaly)
        self.assertEqual(last_res.anomaly_type, "ERROR_CASCADE")

    def test_detects_resource_exhaustion(self) -> None:
        detector = AnomalyDetector()
        res = detector.evaluate(
            TelemetryIn(
                service="inventory-sync",
                endpoint="/api/v1/stock/reserve",
                status_code=200,
                latency_ms=110.0,
                cpu_pct=70.0,
                memory_pct=94.5,
            )
        )
        self.assertTrue(res.is_anomaly)
        self.assertEqual(res.anomaly_type, "RESOURCE_EXHAUSTION")
        self.assertEqual(res.severity.value if res.severity else None, "CRITICAL")

    def test_single_5xx_does_not_pollute_healthy_baseline(self) -> None:
        detector = AnomalyDetector(min_samples=3)
        for _ in range(10):
            detector.evaluate(
                TelemetryIn(
                    service="billing-api",
                    endpoint="/api/v1/invoice",
                    status_code=200,
                    latency_ms=40.0,
                )
            )
        # Single transient 500 (1/11 = 9.1% < 15%, latency 150ms < 180ms spike floor)
        # should not shift the healthy latency baseline
        res = detector.evaluate(
            TelemetryIn(
                service="billing-api",
                endpoint="/api/v1/invoice",
                status_code=500,
                latency_ms=150.0,
            )
        )
        self.assertFalse(res.is_anomaly)
        follow_up = detector.evaluate(
            TelemetryIn(
                service="billing-api",
                endpoint="/api/v1/invoice",
                status_code=200,
                latency_ms=40.0,
            )
        )
        self.assertEqual(follow_up.baseline_ms, 40.0)


class TestPulseGuardAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self.app = create_app(db_path=self._tmp.name, enable_simulator=False)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.client.close()
        self.app.state.engine.db.close()
        for suffix in ("", "-wal", "-shm"):
            path = f"{self._tmp.name}{suffix}"
            if os.path.exists(path):
                os.remove(path)

    def test_health_and_dashboard(self) -> None:
        r = self.client.get("/health")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["status"], "ok")

        ui = self.client.get("/")
        self.assertEqual(ui.status_code, 200)
        self.assertIn("PulseGuard", ui.text)
        self.assertIn("/manifest.json", ui.text)

        manifest = self.client.get("/manifest.json")
        self.assertEqual(manifest.status_code, 200)
        self.assertEqual(manifest.json()["display"], "standalone")

        sw = self.client.get("/sw.js")
        self.assertEqual(sw.status_code, 200)
        self.assertIn("pulseguard-shell", sw.text)

        for icon_path in ("/icon.svg", "/icon-192.png", "/icon-512.png"):
            icon = self.client.get(icon_path)
            self.assertEqual(icon.status_code, 200)
            self.assertGreater(len(icon.content), 100)

    def test_telemetry_incident_deduplication_and_lifecycle(self) -> None:
        # Warm baseline
        for _ in range(10):
            r = self.client.post(
                "/api/v1/telemetry/ingest",
                json={
                    "service": "auth-service",
                    "endpoint": "/api/v1/login",
                    "status_code": 200,
                    "latency_ms": 38.0,
                    "cpu_pct": 22.0,
                    "memory_pct": 40.0,
                },
            )
            self.assertEqual(r.status_code, 201)
            self.assertFalse(r.json()["anomaly"]["is_anomaly"])

        # Trigger two consecutive spikes -> should deduplicate into 1 incident with count=2
        inc_id = None
        for _ in range(2):
            r = self.client.post(
                "/api/v1/telemetry/ingest",
                json={
                    "service": "auth-service",
                    "endpoint": "/api/v1/login",
                    "status_code": 200,
                    "latency_ms": 980.0,
                    "cpu_pct": 81.0,
                    "memory_pct": 52.0,
                },
            )
            self.assertEqual(r.status_code, 201)
            body = r.json()
            self.assertTrue(body["anomaly"]["is_anomaly"])
            self.assertIsNotNone(body["incident"])
            inc_id = body["incident"]["id"]

        incidents = self.client.get("/api/v1/incidents").json()
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["occurrence_count"], 2)
        self.assertEqual(incidents[0]["status"], "OPEN")

        # Acknowledge -> Resolve
        ack = self.client.patch(
            f"/api/v1/incidents/{inc_id}",
            json={"status": "ACKNOWLEDGED", "resolution_note": "Investigating DB locks"},
        )
        self.assertEqual(ack.status_code, 200)
        self.assertEqual(ack.json()["status"], "ACKNOWLEDGED")

        res = self.client.patch(
            f"/api/v1/incidents/{inc_id}",
            json={"status": "RESOLVED", "resolution_note": "Added missing index"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "RESOLVED")
        self.assertIsNotNone(res.json()["resolved_at"])

        # Export CSV
        csv_resp = self.client.get("/api/v1/incidents/export.csv")
        self.assertEqual(csv_resp.status_code, 200)
        self.assertIn("auth-service", csv_resp.text)

    def test_chaos_injection_and_synthetic_probe(self) -> None:
        chaos = self.client.post(
            "/api/v1/chaos/inject",
            json={
                "service": "payment-gateway",
                "fault_type": "db_pool_exhaustion",
                "duration_seconds": 20,
            },
        )
        self.assertEqual(chaos.status_code, 201)

        overview = self.client.get("/api/v1/overview").json()
        self.assertGreaterEqual(overview["open_incidents"], 1)

        services = self.client.get("/api/v1/services")
        self.assertEqual(services.status_code, 200)
        self.assertIn("services", services.json())
        self.assertGreaterEqual(len(services.json()["services"]), 1)

        probe = self.client.post(
            "/api/v1/synthetic/run",
            json={
                "service": "payment-gateway",
                "endpoint": "/api/v1/charge",
                "max_latency_ms": 200.0,
                "expected_status": 200,
            },
        )
        self.assertEqual(probe.status_code, 201)
        self.assertEqual(probe.json()["passed"], 0)

        clear = self.client.post("/api/v1/chaos/clear")
        self.assertEqual(clear.status_code, 200)

        probes = self.client.get("/api/v1/synthetic")
        self.assertEqual(probes.status_code, 200)
        self.assertGreaterEqual(len(probes.json()), 1)

    def test_logs_metrics_filtering_and_incident_validation(self) -> None:
        # Ingest structured logs and verify filtering
        log_resp = self.client.post(
            "/api/v1/logs/ingest",
            json={
                "service": "order-api",
                "level": "ERROR",
                "message": "Database deadlock on checkout",
                "trace_id": "trc-test-123",
                "metadata": {"attempt": 2},
            },
        )
        self.assertEqual(log_resp.status_code, 201)

        self.client.post(
            "/api/v1/logs/ingest",
            json={
                "service": "auth-service",
                "level": "INFO",
                "message": "User login ok",
            },
        )

        filtered = self.client.get(
            "/api/v1/logs", params={"service": "order-api", "level": "ERROR", "search": "deadlock"}
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual(len(filtered.json()), 1)
        self.assertEqual(filtered.json()[0]["trace_id"], "trc-test-123")

        # Metrics filter by service
        self.client.post(
            "/api/v1/telemetry/ingest",
            json={"service": "order-api", "endpoint": "/api/v1/orders", "status_code": 200, "latency_ms": 50.0},
        )
        self.client.post(
            "/api/v1/telemetry/ingest",
            json={"service": "auth-service", "endpoint": "/api/v1/login", "status_code": 200, "latency_ms": 30.0},
        )
        metrics = self.client.get("/api/v1/metrics", params={"service": "order-api"})
        self.assertEqual(metrics.status_code, 200)
        self.assertEqual(len(metrics.json()), 1)
        self.assertEqual(metrics.json()[0]["service"], "order-api")

        # Invalid status query parameter returns 422; unknown incident returns 404
        bad_status = self.client.get("/api/v1/incidents", params={"status": "BOGUS"})
        self.assertEqual(bad_status.status_code, 422)

        missing = self.client.patch("/api/v1/incidents/99999", json={"status": "RESOLVED"})
        self.assertEqual(missing.status_code, 404)

    def test_reopening_resolved_incident_clears_resolved_at(self) -> None:
        r = self.client.post(
            "/api/v1/telemetry/ingest",
            json={
                "service": "payment-gateway",
                "endpoint": "/api/v1/charge",
                "status_code": 200,
                "latency_ms": 950.0,
            },
        )
        inc_id = r.json()["incident"]["id"]

        resolved = self.client.patch(f"/api/v1/incidents/{inc_id}", json={"status": "RESOLVED"})
        self.assertEqual(resolved.status_code, 200)
        self.assertIsNotNone(resolved.json()["resolved_at"])

        reopened = self.client.patch(f"/api/v1/incidents/{inc_id}", json={"status": "OPEN"})
        self.assertEqual(reopened.status_code, 200)
        self.assertEqual(reopened.json()["status"], "OPEN")
        self.assertIsNone(reopened.json()["resolved_at"])

        valid_open = self.client.get("/api/v1/incidents", params={"status": "OPEN"})
        self.assertEqual(valid_open.status_code, 200)
        self.assertEqual(len(valid_open.json()), 1)


if __name__ == "__main__":
    unittest.main()
