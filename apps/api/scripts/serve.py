from __future__ import annotations

import os
import sys
from pathlib import Path

import uvicorn

APP_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = Path(__file__).resolve().parents[3]
for source_root in (REPO_ROOT, APP_ROOT):
    if str(source_root) not in sys.path:
        sys.path.insert(0, str(source_root))

from proxima_api.main import create_app
from proxima_api.logging_config import uvicorn_log_config
from proxima_api.settings import DEFAULT_CONFIG


def env_path(name: str, default: Path) -> str:
    return os.environ.get(name, str(default))


def env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def default_data_dir() -> Path:
    """Per-OS default for runtime data (DB, projects, profiles). Overridable via
    PROXIMA_WORKSPACE_ROOT."""
    if os.name == "nt":  # Windows
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "proxima"
    if sys.platform == "darwin":  # macOS
        return Path.home() / "Library" / "Application Support" / "proxima"
    return Path.home() / ".local" / "share" / "proxima"  # Linux/XDG


workspace_root = Path(env_path("PROXIMA_WORKSPACE_ROOT", default_data_dir()))
web_dist = Path(env_path("PROXIMA_WEB_DIST", REPO_ROOT / "apps/web/dist"))
projectctl = Path(
    env_path("PROXIMA_PROJECTCTL", REPO_ROOT / "infra/scripts/projectctl")
)


# Only pure config assembly may run at import time. The app itself is built
# inside the __main__ guard, NEVER at module level: the server spawns
# multiprocessing workers with the "spawn" start method (graph builds), and a
# spawn child re-imports this __main__ module - a module-level create_app()
# made every such child re-run the whole boot sequence (DB migrations, settle
# sweeps, provisioning) against the LIVE database with whatever code is
# currently on disk, i.e. version-skewed against the running parent. Found
# while shipping prune C4: a graph build applied a pending migration
# mid-session, hours before the actual deploy.
config = (
    {
        "database_path": env_path("PROXIMA_DB_PATH", workspace_root / "proxima.db"),
        "workspace_root": str(workspace_root),
        "hermes_profiles_root": env_path(
            "PROXIMA_HERMES_PROFILES_ROOT", workspace_root / "hermes-profiles"
        ),
        "projectctl_path": str(projectctl),
        "projectctl_command": os.environ.get("PROXIMA_PROJECTCTL_COMMAND", "").split()
        or None,
        # Off by default (single-user $HOME install). The /srv multi-user root
        # deployment sets PROXIMA_MANAGE_OS_ACL=1 to enable ownership/ACL ops.
        "manage_os_acl": env_bool("PROXIMA_MANAGE_OS_ACL", False),
        "web_dist_path": str(web_dist),
        "source_hermes_home": os.environ.get("PROXIMA_SOURCE_HERMES_HOME") or None,
        "hermes_bin": os.environ.get("PROXIMA_HERMES_BIN") or None,
        "refresh_credentials": env_bool("PROXIMA_REFRESH_CREDENTIALS", True),
        # Capability bundle (T8): unset -> <repo root>/bundled-skills via normalize_config.
        "bundled_skills_dir": os.environ.get("PROXIMA_BUNDLED_SKILLS_DIR") or None,
        "run_timeout_seconds": env_int("PROXIMA_RUN_TIMEOUT_SECONDS", 900),
        "run_continuation_limit": env_int(
            "PROXIMA_RUN_CONTINUATION_LIMIT",
            int(DEFAULT_CONFIG["run_continuation_limit"]),
        ),
        "max_upload_bytes": env_int("PROXIMA_MAX_UPLOAD_MB", 100) * 1024 * 1024,
        "run_worker_poll_interval_ms": env_int("PROXIMA_RUN_WORKER_POLL_MS", 250),
        # Graph fan-out is bounded by both of these: the graph budget decides how
        # many nodes are dispatched, the worker decides how many actually execute.
        "run_worker_concurrency": env_int(
            "PROXIMA_RUN_WORKER_CONCURRENCY",
            int(DEFAULT_CONFIG["run_worker_concurrency"]),
        ),
        "start_worker": env_bool("PROXIMA_START_WORKER", True),
        # Master Task-agent slots (S1): documented and read by the uvicorn
        # entrypoint, but this install path dropped the override entirely.
        "master_max_parallel": env_int(
            "PROXIMA_MASTER_MAX_PARALLEL",
            int(DEFAULT_CONFIG["master_max_parallel"]),
        ),
        # Identity-doc projection refresh cadence (S2c), mirrored from main.py.
        "container_registry_refresh_seconds": env_int(
            "PROXIMA_CONTAINER_REGISTRY_REFRESH_SECONDS",
            int(DEFAULT_CONFIG["container_registry_refresh_seconds"]),
        ),
        # Stall/heartbeat/archive knobs (S3/C5): registered in DEFAULT_CONFIG,
        # overridable on both entrypoints.
        "run_stale_seconds": env_int(
            "PROXIMA_RUN_STALE_SECONDS",
            int(DEFAULT_CONFIG["run_stale_seconds"]),
        ),
        "run_heartbeat_seconds": env_int(
            "PROXIMA_RUN_HEARTBEAT_SECONDS",
            int(DEFAULT_CONFIG["run_heartbeat_seconds"]),
        ),
        "job_archive_days": env_int(
            "PROXIMA_JOB_ARCHIVE_DAYS",
            int(DEFAULT_CONFIG["job_archive_days"]),
        ),
        "start_scheduler": env_bool(
            "PROXIMA_START_SCHEDULER", bool(DEFAULT_CONFIG["start_scheduler"])
        ),
        "graph_node_concurrency": env_int(
            "PROXIMA_GRAPH_NODE_CONCURRENCY",
            int(DEFAULT_CONFIG["graph_node_concurrency"]),
        ),
        "graph_query_max_depth": env_int(
            "PROXIMA_GRAPH_QUERY_MAX_DEPTH",
            int(DEFAULT_CONFIG["graph_query_max_depth"]),
        ),
        "graph_query_timeout_ms": env_int(
            "PROXIMA_GRAPH_QUERY_TIMEOUT_MS",
            int(DEFAULT_CONFIG["graph_query_timeout_ms"]),
        ),
        "graph_query_token_budget": env_int(
            "PROXIMA_GRAPH_QUERY_TOKEN_BUDGET",
            int(DEFAULT_CONFIG["graph_query_token_budget"]),
        ),
        "graph_query_result_limit": env_int(
            "PROXIMA_GRAPH_QUERY_RESULT_LIMIT",
            int(DEFAULT_CONFIG["graph_query_result_limit"]),
        ),
        "graph_build_timeout_seconds": env_int(
            "PROXIMA_GRAPH_BUILD_TIMEOUT_SECONDS",
            int(DEFAULT_CONFIG["graph_build_timeout_seconds"]),
        ),
        "graph_max_bytes": env_int(
            "PROXIMA_GRAPH_MAX_BYTES", int(DEFAULT_CONFIG["graph_max_bytes"])
        ),
        "graph_semantic_egress_enabled": env_bool(
            "PROXIMA_GRAPH_SEMANTIC_EGRESS", False
        ),
        "seed_users": [],
        # Single-user owner identity. The password/session gate is established by
        # first-run setup.
        "single_user_name": os.environ.get("PROXIMA_SINGLE_USER_NAME") or "owner",
        # Point claude-code runner at live ~/.claude (full skills/plugins/rules/memory).
        "claude_live_home": env_bool("PROXIMA_CLAUDE_LIVE_HOME", False),
        "link_roots": [
            p
            for p in os.environ.get(
                "PROXIMA_LINK_ROOTS", os.path.expanduser("~")
            ).split(":")
            if p
        ],
        # Per-app remote preview: <slug>.<apps_domain> rides the tunnel; cf_* creds
        # let the app create/remove that hostname. Unset ⇒ local-only preview.
        "apps_domain": os.environ.get("PROXIMA_APPS_DOMAIN") or None,
        # Interface for per-app preview relay ports (remote preview without an apps
        # domain). Default "auto": the tailnet interface if present, else loopback -
        # never 0.0.0.0 unless explicitly set. "off" disables relays.
        "preview_bind_host": os.environ.get("PROXIMA_PREVIEW_BIND")
        or DEFAULT_CONFIG["preview_bind_host"],
        "preview_profile": (
            os.environ.get("PROXIMA_PREVIEW_PROFILE")
            or DEFAULT_CONFIG["preview_profile"]
        ),
        "preview_scope_state_root": (
            os.environ.get("PROXIMA_PREVIEW_SCOPE_STATE_ROOT") or None
        ),
        # Browser-tab label (e.g. "STAGING") so staging/prod tabs aren't confused.
        "env_name": (os.environ.get("PROXIMA_ENV_NAME") or "").strip() or None,
        "cf_api_token": os.environ.get("PROXIMA_CF_API_TOKEN") or None,
        "cf_account_id": os.environ.get("PROXIMA_CF_ACCOUNT_ID") or None,
        "cf_tunnel_id": os.environ.get("PROXIMA_CF_TUNNEL_ID") or None,
        "cf_zone": os.environ.get("PROXIMA_CF_ZONE") or None,
        "cf_zone_id": os.environ.get("PROXIMA_CF_ZONE_ID") or None,
        # Release update check — PROXIMA_UPDATE_CHECK=0 disables the periodic
        # phone-home; PROXIMA_UPDATE_REPO points forks at their own releases.
        "update_check": env_bool(
            "PROXIMA_UPDATE_CHECK", bool(DEFAULT_CONFIG["update_check"])
        ),
        "update_repo": os.environ.get("PROXIMA_UPDATE_REPO")
        or DEFAULT_CONFIG["update_repo"],
        "update_token": os.environ.get("PROXIMA_UPDATE_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or None,
        # systemd --user unit Diagnostics reads via journalctl (CLI + staging use the same env).
        "service_name": (
            os.environ.get("PROXIMA_SERVICE_NAME") or DEFAULT_CONFIG["service_name"]
        ).strip()
        or DEFAULT_CONFIG["service_name"],
    }
)


if __name__ == "__main__":
    app = create_app(config)
    uvicorn.run(
        app,
        host=os.environ.get("PROXIMA_HOST", "127.0.0.1"),
        port=env_int("PROXIMA_PORT", 8765),
        log_config=uvicorn_log_config(),
        # Without a bound, uvicorn waits forever for open connections (the UI
        # keeps long-lived SSE/poll requests open), so every service stop hung
        # until systemd's TimeoutStopSec SIGKILLed the process and lifespan
        # shutdown never ran. Keep this below the unit's TimeoutStopSec (20s).
        timeout_graceful_shutdown=env_int("PROXIMA_GRACEFUL_SHUTDOWN_SECONDS", 10),
    )
