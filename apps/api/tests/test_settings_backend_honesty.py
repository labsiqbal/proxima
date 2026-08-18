"""Settings backend honesty (flow redesign 2026-08-18, slice A3).

S1/S2/S3: serve.py and main.py _config_from_env read the same documented knobs;
hidden cfg.get keys are registered in DEFAULT_CONFIG + env.
S8: a media provider switch drops the old provider's apiKey.
S9: PUT /api/settings/master validates everything before writing anything.
F6: GET /api/settings/master reads back the runner_id PUT wrote.
S12: loose PUT validation (stringly bools, non-string fields) is a 422.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from proxima_api import app_settings
from proxima_api.main import _config_from_env, create_app
from proxima_api.settings import DEFAULT_CONFIG

SERVE = Path(__file__).resolve().parents[1] / "scripts" / "serve.py"

HIDDEN_KEY_DEFAULTS = {
    "run_stale_seconds": 60,
    "run_heartbeat_seconds": 10,
    "job_archive_days": 30,
    "start_scheduler": True,
}

HIDDEN_KEY_ENV = {
    "PROXIMA_RUN_STALE_SECONDS": ("run_stale_seconds", "120", 120),
    "PROXIMA_RUN_HEARTBEAT_SECONDS": ("run_heartbeat_seconds", "30", 30),
    "PROXIMA_JOB_ARCHIVE_DAYS": ("job_archive_days", "10", 10),
}


def _serve_config(env: dict[str, str] | None = None):
    """Load scripts/serve.py fresh with the given env, return its config dict."""
    import os

    old = {k: os.environ.get(k) for k in (env or {})}
    os.environ.update(env or {})
    try:
        spec = importlib.util.spec_from_file_location("serve_honesty_probe", SERVE)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return dict(module.config)
    finally:
        for key, value in old.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


# ── S3/C5: hidden keys registered ────────────────────────────────────────────


def test_hidden_config_keys_registered_in_default_config():
    for key, default in HIDDEN_KEY_DEFAULTS.items():
        assert DEFAULT_CONFIG[key] == default


# ── S1/S2/S3: entrypoint symmetry ────────────────────────────────────────────


def test_serve_reads_master_max_parallel_and_registry_refresh():
    cfg = _serve_config(
        {
            "PROXIMA_MASTER_MAX_PARALLEL": "7",
            "PROXIMA_CONTAINER_REGISTRY_REFRESH_SECONDS": "9",
        }
    )
    assert cfg["master_max_parallel"] == 7
    assert cfg["container_registry_refresh_seconds"] == 9


def test_serve_config_defaults_include_master_max_parallel():
    cfg = _serve_config()
    assert cfg["master_max_parallel"] == int(DEFAULT_CONFIG["master_max_parallel"])
    assert cfg["container_registry_refresh_seconds"] == int(
        DEFAULT_CONFIG["container_registry_refresh_seconds"]
    )


@pytest.mark.parametrize(
    "env_name,key,raw,expected",
    [(env, *rest) for env, rest in HIDDEN_KEY_ENV.items()],
)
def test_serve_reads_hidden_key_env(env_name, key, raw, expected):
    assert _serve_config({env_name: raw})[key] == expected


def test_serve_reads_start_scheduler_env():
    assert _serve_config({"PROXIMA_START_SCHEDULER": "0"})["start_scheduler"] is False
    assert _serve_config()["start_scheduler"] is True


@pytest.mark.parametrize(
    "env_name,key,raw,expected",
    [(env, *rest) for env, rest in HIDDEN_KEY_ENV.items()],
)
def test_main_config_from_env_reads_hidden_key_env(
    monkeypatch, env_name, key, raw, expected
):
    monkeypatch.setenv(env_name, raw)
    assert _config_from_env()[key] == expected


def test_main_config_from_env_reads_start_scheduler(monkeypatch):
    monkeypatch.setenv("PROXIMA_START_SCHEDULER", "0")
    assert _config_from_env()["start_scheduler"] is False
    monkeypatch.setenv("PROXIMA_START_SCHEDULER", "1")
    assert _config_from_env()["start_scheduler"] is True


def test_single_user_name_defaults_to_owner_on_both_entrypoints(monkeypatch):
    monkeypatch.delenv("PROXIMA_SINGLE_USER_NAME", raising=False)
    assert _config_from_env()["single_user_name"] == "owner"
    assert _serve_config()["single_user_name"] == "owner"


# ── Route-level fixes ────────────────────────────────────────────────────────


def _client(tmp_path: Path):
    app = create_app(
        {
            "database_path": str(tmp_path / "proxima.db"),
            "workspace_root": str(tmp_path / "workspace"),
            "projectctl_path": "/usr/bin/true",
            "seed_users": [{"username": "owner", "os_user": "owner"}],
            "start_worker": False,
        }
    )
    client = TestClient(app)
    token = client.post("/auth/auto").json()["token"]
    client.headers.update({"Authorization": f"Bearer {token}"})
    return app, client


# ── S8: provider switch drops the old apiKey ─────────────────────────────────


def test_image_gen_provider_switch_drops_old_api_key(tmp_path):
    _app, c = _client(tmp_path)
    assert c.put("/api/settings/image-gen", json={
        "provider": "openai-compatible",
        "baseUrl": "https://example.test/v1",
        "model": "image-model",
        "apiKey": "secret-key",
    }).status_code == 200

    r = c.put("/api/settings/image-gen", json={"provider": "higgsfield"})

    assert r.status_code == 200, r.text
    assert r.json()["hasApiKey"] is False
    stored = app_settings.get_json(c.app.state.db, app_settings.IMAGE_GEN_KEY)
    assert stored["provider"] == "higgsfield"
    assert stored["apiKey"] is None


def test_image_gen_same_provider_empty_key_is_preserved(tmp_path):
    _app, c = _client(tmp_path)
    assert c.put("/api/settings/image-gen", json={
        "provider": "openai-compatible",
        "apiKey": "secret-key",
    }).status_code == 200

    r = c.put("/api/settings/image-gen", json={"model": "new-model"})

    assert r.status_code == 200, r.text
    assert r.json()["hasApiKey"] is True


def test_video_gen_provider_switch_drops_old_api_key(tmp_path):
    _app, c = _client(tmp_path)
    # Only one selectable video provider today, so seed a retired provider row
    # to exercise the switch path.
    app_settings.set_json(c.app.state.db, app_settings.VIDEO_GEN_KEY, {
        "provider": "retired-vid", "apiKey": "secret-key",
        "baseUrl": None, "model": None,
    })

    r = c.put("/api/settings/video-gen", json={"provider": "openai-compatible"})

    assert r.status_code == 200, r.text
    assert r.json()["hasApiKey"] is False
    stored = app_settings.get_json(c.app.state.db, app_settings.VIDEO_GEN_KEY)
    assert stored["provider"] == "openai-compatible"
    assert stored["apiKey"] is None


# ── S12: strict PUT validation ───────────────────────────────────────────────


def test_permissions_rejects_stringly_bool(tmp_path):
    _app, c = _client(tmp_path)
    r = c.put("/api/settings/permissions", json={"auto_approve": "false"})
    assert r.status_code == 422
    # Nothing written: the setting stays at its default off state.
    assert c.get("/api/settings/permissions").json() == {"auto_approve": False}


def test_permissions_accepts_a_real_bool(tmp_path):
    _app, c = _client(tmp_path)
    r = c.put("/api/settings/permissions", json={"auto_approve": True})
    assert r.status_code == 200
    assert r.json() == {"auto_approve": True}


def test_higgsfield_rejects_non_string_model(tmp_path):
    _app, c = _client(tmp_path)
    r = c.put("/api/settings/higgsfield", json={"imageModel": 123})
    assert r.status_code == 422


def test_image_gen_rejects_non_string_fields(tmp_path):
    _app, c = _client(tmp_path)
    assert c.put("/api/settings/image-gen", json={"model": 123}).status_code == 422
    assert (
        c.put("/api/settings/image-gen", json={"baseUrl": {"x": 1}}).status_code
        == 422
    )
    assert c.put("/api/settings/image-gen", json={"apiKey": 42}).status_code == 422
    assert c.put("/api/settings/image-gen", json={"provider": 5}).status_code == 422


def test_video_gen_rejects_non_string_fields(tmp_path):
    _app, c = _client(tmp_path)
    assert c.put("/api/settings/video-gen", json={"model": 123}).status_code == 422
    assert (
        c.put("/api/settings/video-gen", json={"baseUrl": ["x"]}).status_code == 422
    )


# ── S9 + F6: PUT /api/settings/master ────────────────────────────────────────


def _allow_codex(monkeypatch):
    monkeypatch.setattr(
        "proxima_api.routes.master.master_runner_conformance",
        lambda runner_id: (runner_id == "codex", ""),
    )


def test_put_master_validates_budgets_before_writing_runner_id(tmp_path, monkeypatch):
    """A 422 from budget validation must leave master.runner_id unwritten (S9)."""
    _app, c = _client(tmp_path)
    _allow_codex(monkeypatch)

    r = c.put(
        "/api/settings/master",
        json={"runner_id": "codex", "budget_turns": "not-an-int"},
    )

    assert r.status_code == 422
    assert app_settings.get_setting(c.app.state.db, "master.runner_id") in (None, "")


def test_put_master_validates_booleans_before_writing_runner_id(tmp_path, monkeypatch):
    _app, c = _client(tmp_path)
    _allow_codex(monkeypatch)

    r = c.put(
        "/api/settings/master",
        json={"runner_id": "codex", "unattended": "yes"},
    )

    assert r.status_code == 422
    assert app_settings.get_setting(c.app.state.db, "master.runner_id") in (None, "")


def test_master_runner_id_round_trips_what_put_wrote(tmp_path, monkeypatch):
    """PUT X -> GET returns X (F6), and the value lands in the stored setting."""
    _app, c = _client(tmp_path)
    _allow_codex(monkeypatch)

    put = c.put("/api/settings/master", json={"runner_id": "codex"})
    assert put.status_code == 200, put.text
    assert put.json()["runner_id"] == "codex"

    got = c.get("/api/settings/master")
    assert got.status_code == 200, got.text
    assert got.json()["runner_id"] == "codex"
    assert app_settings.get_setting(c.app.state.db, "master.runner_id") == "codex"
