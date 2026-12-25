"""Unit and integration tests for the Medicare & Health Guidance Assistant module."""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.main import create_app


class TestMedicareAssistant(unittest.TestCase):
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

    def test_medicare_landing_page_and_status(self) -> None:
        page = self.client.get("/medicare")
        self.assertEqual(page.status_code, 200)
        self.assertIn("MEDICARE_AI", page.text)
        self.assertIn("matrixBg", page.text)

        with patch.dict(os.environ, {"MEDICARE_LLM_PROVIDER": "local"}, clear=False):
            status = self.client.get("/api/v1/medicare/status")
            self.assertEqual(status.status_code, 200)
            body = status.json()
            self.assertEqual(body["active_provider"], "local-kb")
            self.assertFalse(body["llm_configured"])
            self.assertTrue(body["stateless_privacy"])
            self.assertGreaterEqual(len(body["quick_topics"]), 4)

    def test_medicare_coverage_query(self) -> None:
        with patch.dict(os.environ, {"MEDICARE_LLM_PROVIDER": "local"}, clear=False):
            resp = self.client.post(
                "/api/v1/medicare/chat",
                json={"message": "Explain Medicare Part A, Part B, Part C, and Part D"},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertEqual(body["category"], "medicare_coverage")
            self.assertEqual(body["triage_level"], "INFO")
            self.assertFalse(body["is_emergency"])
            self.assertIn("Part A", body["reply"])
            self.assertIn("Part D", body["reply"])
            self.assertTrue(body["disclaimer"])

    def test_emergency_red_flag_overrides_and_alerts(self) -> None:
        # Even if an LLM key were set, emergency red flags must immediately return EMERGENCY
        with patch.dict(
            os.environ,
            {"MEDICARE_LLM_PROVIDER": "gemini", "GEMINI_API_KEY": "fake-key"},
            clear=False,
        ):
            resp = self.client.post(
                "/api/v1/medicare/chat",
                json={"message": "I have chest pain and shortness of breath right now"},
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            self.assertTrue(body["is_emergency"])
            self.assertEqual(body["triage_level"], "EMERGENCY")
            self.assertEqual(body["provider"], "local-kb")
            self.assertIn("911", " ".join(body["otc_and_care_options"]))

    def test_patient_context_generates_safety_notes_without_storing_phi(self) -> None:
        with patch.dict(os.environ, {"MEDICARE_LLM_PROVIDER": "local"}, clear=False):
            resp = self.client.post(
                "/api/v1/medicare/chat",
                json={
                    "message": "I have a fever and body aches",
                    "patient_context": {
                        "age_range": "65+",
                        "duration": "2 days",
                        "conditions": "kidney disease, hypertension",
                        "allergies": "penicillin",
                        "current_medications": "warfarin",
                    },
                },
            )
            self.assertEqual(resp.status_code, 200)
            body = resp.json()
            notes = " ".join(body["safety_notes"]).lower()
            self.assertIn("blood thinner", notes)
            self.assertIn("kidney", notes)
            self.assertIn("penicillin", notes)
            self.assertIn("65+", notes)

            # Verify no PHI was saved to SQLite logs/metrics/incidents
            self.assertEqual(self.client.get("/api/v1/logs").json(), [])
            self.assertEqual(self.client.get("/api/v1/incidents").json(), [])


if __name__ == "__main__":
    unittest.main()
