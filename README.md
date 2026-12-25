# PulseGuard — Real-Time API Observability, Anomaly Detection & Incident Triage Engine

![Python 3.11](https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.111+-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![SQLite WAL](https://img.shields.io/badge/SQLite-WAL%20Mode-003B57?style=for-the-badge&logo=sqlite&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Ready-2496ED?style=for-the-badge&logo=docker&logoColor=white)
![License: MIT](https://img.shields.io/badge/License-MIT-22C55E?style=for-the-badge)

**PulseGuard** is a lightweight, real-time production observability and incident-triage engine built for modern microservice architectures. It ingests live API telemetry and structured logs, runs **EWMA + Rolling Z-Score statistical anomaly detection**, deduplicates alert storms into actionable incidents with **automated root-cause hints**, and streams live operational health to a dark-mode Operations Command Center via **Server-Sent Events (SSE)**.

> Built to solve a real production engineering problem: catching silent P95 latency regressions, 5xx cascades, DB connection pool exhaustion, and memory leaks **before** customers report them.

---

## System Architecture

```mermaid
flowchart LR
    A["Microservices / Chaos Simulator"] -->|POST /telemetry & /logs| B["FastAPI Ingestion API"]
    B --> C["EWMA + Z-Score Anomaly Engine"]
    B --> D["SQLite WAL Time-Series Store"]
    C -->|Fingerprint Deduplication| E["Incident Triage & Root-Cause Correlator"]
    E --> D
    B -->|Real-Time SSE /api/v1/stream| F["Operations Dashboard UI"]
    G["Synthetic QA Probes"] --> B
    D -->|CSV Audit Export| H["Post-Mortem / SLA Reports"]
```

---

## Core Engineering Capabilities

- **Statistical Anomaly Detection (`app/anomaly.py`)**: Uses per-service rolling windows (Exponentially Weighted Moving Average + Z-Score `>= 2.8`) combined with SLA breach guardrails to detect latency spikes, 5xx error cascades, and CPU/memory exhaustion without polluting healthy baselines.
- **Alert Deduplication & Root-Cause Triage (`app/database.py`)**: Fingerprints active anomalies (`service:anomaly_type`) so 100 repeated spikes update a single incident counter instead of paging engineers 100 times. Tracks full incident lifecycle (`OPEN` → `ACKNOWLEDGED` → `RESOLVED`) and computes live **MTTR** and **SLA Uptime %**.
- **Interactive Chaos Engineering Panel (`app/simulator.py`)**: Simulate realistic traffic across 5 microservices (`auth-service`, `payment-gateway`, `order-api`, `inventory-sync`, `notification-worker`) and inject live faults (`latency_spike`, `error_cascade`, `db_pool_exhaustion`, `memory_pressure`) directly from the dashboard.
- **Synthetic QA Health Probes (`/api/v1/synthetic/run`)**: Run on-demand SLA validation assertions (expected HTTP status + max latency threshold) and log pass/fail audit history.
- **Real-Time Streaming Dashboard (`app/static/index.html`)**: Zero-build dark-mode operations UI with live HTML5 Canvas telemetry chart, anomaly red-dot markers, service health matrix, filterable structured log tail, and one-click CSV incident export.
- **Production DevOps Ready**: Includes `Dockerfile` with `HEALTHCHECK`, `docker-compose.yml`, and automated **GitHub Actions CI** (`.github/workflows/ci.yml`).

---

## Tech Stack

| Layer | Technology | Purpose |
| :--- | :--- | :--- |
| **Backend API** | Python 3.11, FastAPI, Uvicorn, Pydantic v2 | Async REST ingestion, OpenAPI docs, SSE live streaming |
| **Detection Engine** | Rolling Z-Score & EWMA (Pure Python) | Sub-millisecond anomaly scoring & root-cause correlation |
| **Persistence** | SQLite (WAL mode) + Indexed SQL Schema | Zero-config local storage with P50/P95/MTTR analytics |
| **Frontend UI** | HTML5, CSS3, Vanilla JS, Canvas 2D, EventSource | Real-time Operations Command Center with zero build friction |
| **Testing & CI/CD** | `unittest` / `pytest`, FastAPI `TestClient`, GitHub Actions | Automated unit + integration test suite & Docker CI verification |
| **Containerization** | Docker, Docker Compose | One-command reproducible deployment |

---

## Quick Start

### Option 1: One-Click Windows App Launcher
Double-click **`Start-PulseGuard.bat`** (auto-detects your Python environment, starts the server, and opens the app in your browser). Use **`Stop-PulseGuard.bat`** to stop it.

### Install as a Desktop / Mobile App (PWA)
Open `http://127.0.0.1:8000` in Chrome or Edge and click **`[+ INSTALL_APP]`** (or the browser's install icon) to launch PulseGuard as a standalone app window with quick shortcuts, **Font: Clean / Mono** reading toggle, **FX: On / Off** toggle, **Quick Guide**, toast alerts, a mobile bottom navigation bar, and the privacy-first **Everyday Health Toolkit** (**BMI Calculator**, **Daily Medication & Water Tracker**, **Vitals Logger with CSV export**, and **Emergency/First-Aid Quick Reference** — all stored strictly on your device via `localStorage`).

### Option 2: Run Locally (Python 3.11+)
```bash
git clone https://github.com/Ravikumarpeddinti/pulseguard.git
cd pulseguard
python -m venv .venv
source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
uvicorn app.main:app --reload
```
Open **`http://127.0.0.1:8000`** for the live dashboard and **`http://127.0.0.1:8000/docs`** for interactive OpenAPI documentation.

### Option 2: Run with Docker
```bash
docker compose up --build
```

### Run Automated Tests
```bash
pytest -v
# or without pytest installed:
python -m unittest discover -s tests -v
```

---

## Key API Endpoints

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/` | Unified 3D green/black hacker-mode Command Center (SRE Telemetry + Medicare AI Chat Agent) |
| `GET` | `/health` | Service liveness health check |
| `POST` | `/api/v1/telemetry/ingest` | Ingest a microservice telemetry event and run anomaly detection |
| `POST` | `/api/v1/logs/ingest` | Ingest a structured log entry with trace ID & metadata |
| `GET` | `/api/v1/overview` | Rolling P95 latency, error rate %, SLA uptime, MTTR, and service health matrix |
| `GET` | `/api/v1/services` | Service health matrix (`services` array from rolling overview stats) |
| `GET` | `/api/v1/metrics` | Recent telemetry time-series samples (optional `service` & `limit` filters) |
| `GET` | `/api/v1/logs` | Recent structured logs (optional `service`, `level`, `search` & `limit` filters) |
| `GET` | `/api/v1/incidents` | List deduplicated incidents ordered by priority |
| `PATCH` | `/api/v1/incidents/{id}` | Acknowledge or resolve an incident with resolution notes |
| `GET` | `/api/v1/incidents/export.csv` | Download incident history as CSV for post-mortem review |
| `POST` | `/api/v1/chaos/inject` | Inject a live fault (`latency_spike`, `error_cascade`, `db_pool_exhaustion`, `memory_pressure`) |
| `POST` | `/api/v1/chaos/clear` | Clear all active injected chaos faults |
| `POST` | `/api/v1/synthetic/run` | Execute an automated QA/SLA synthetic health probe |
| `GET` | `/api/v1/synthetic` | List recent synthetic QA probe results |
| `GET` | `/api/v1/stream` | Server-Sent Events (SSE) live stream for metrics, logs, and incidents |
| `GET` | `/medicare` | Same unified console auto-focused on the **Medicare & Health AI** view |
| `GET` | `/api/v1/medicare/status` | Active assistant engine (`local-kb`, `gemini`, or `openai`), privacy status & quick topics |
| `POST` | `/api/v1/medicare/chat` | Stateless educational Medicare & symptom triage chat with red-flag safety checks |

### Optional AI Mode for `/medicare`
By default, `/medicare` runs completely offline using its built-in safe knowledge base and red-flag emergency guard. To enable live AI replies (with automatic local safety fallback), set one of:
```bash
export GEMINI_API_KEY="your-key"        # optional: GEMINI_MODEL="gemini-2.5-flash"
# or
export OPENAI_API_KEY="your-key"        # optional: OPENAI_MODEL="gpt-4o-mini"
# optional override: MEDICARE_LLM_PROVIDER="auto" | "gemini" | "openai" | "local"
```

---

## Author

**Peddinti Ravi Kumar** — [LinkedIn](https://www.linkedin.com/in/peddintiravikumar/)
