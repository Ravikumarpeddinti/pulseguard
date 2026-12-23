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


if __name__ == "__main__":
    unittest.main()
