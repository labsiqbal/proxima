# apps/api/proxima_api/ (map)

The FastAPI control plane backend. Large module count - navigate by concern:

- Entry: `main.py` (app assembly), `route_deps.py` (DI), `settings.py`, `app_settings.py`
- HTTP surface: `routes/` (one module per domain)
- Runners/orchestration: `acp.py`, `worker.py`, `apprunner.py`, `codex_appserver.py`, `run_prompting.py`, `graph_advancers.py`
- Master desk: `master_*.py`, `codex_master_proxy.py`
- Chat: `chat_*.py`, `commands.py`, `context_router.py`, `envelope.py`
- Tasks/jobs: `job_*.py`, `activity_guardian.py`, `reviews` via `routes/reviews.py`
- State: `db.py`, `event_hub.py`, `event_types.py`, `event_payloads.py`
- Projects/containers: `container_*.py`, `fsapi.py`, `directory_handles.py`
- Media/design: `design_scenes.py`, `brand_extract.py`, `artifact_registry.py`, `artifacts.py`

Tests live beside the app under `apps/api/tests/`. This file is only a map;
rules and the docs contract live in the root [AGENTS.md](../../../AGENTS.md).
