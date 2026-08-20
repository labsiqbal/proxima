# scripts/ (map)

Operational scripts. Entry points a maintainer actually runs:

- `proxima` - the main CLI (install/start/stop/dev); see QUICKSTART.md
- `gen_docs.py` - regenerates `docs/reference/api.md` + `database.md`; run after route/schema changes
- `install-*` - platform installers; `dev/`, `build/` - local dev and build helpers
- `accessibility-audit*.mjs` - a11y audit; `backup/` - backup helpers
- `browser-harness/`, `capture-linux-daily-driver-evidence.mjs` - evidence capture

This file is only a map; rules live in the root [AGENTS.md](../AGENTS.md).
