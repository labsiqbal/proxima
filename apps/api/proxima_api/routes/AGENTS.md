# apps/api/proxima_api/routes/ (map)

HTTP route modules, one per domain. Registered from `main.py`; shared
dependencies come from `route_deps.py`.

- `chat.py`, `work.py`, `master.py` - the core loop surfaces
- `projects.py`, `containers.py`, `files.py` - workspace and filesystem APIs
- `reviews.py`, `graphs.py`, `graph.py` - tasks, workflows, review gates
- `design.py`, `wiki.py`, `icm.py` - Design Studio, knowledge, context
- `auth.py`, `admin.py`, `archive.py`, `update.py`, `profiles.py` - account and housekeeping

Route or schema changes require `scripts/gen_docs.py` + a docs commit in the
same change (root AGENTS.md docs contract). This file is only a map.
