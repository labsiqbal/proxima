"""Phase-1 slice A1: honest cancel semantics.

- User-cancel recycles (kills) the runner process, not just fire-and-forget
  session/cancel (K1), with the correct cache_scope key (C10).
- Cancelling a run of a plain (non-Master) Task marks the job 'cancelled',
  settles the delegation ledger, and gives dependents an honest 'cancelled'
  blocker (K2); the orphan-job reaper leaves cancelled jobs alone.
- Timeout reasons name the actual runner via spec.display_name (C11).
"""
from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from proxima_api.main import create_app
from proxima_api.runner_specs import runner_spec
from proxima_api.task_delegation import DependencyRequest, TaskDelegationRequest


class FakeAcpProcess:
    def __init__(self, behavior: str = "stream"):
        self.behavior = behavior
        self.cancelled = False

    async def load_session(self, session_id, cwd):
        raise Exception("not loadable")

    async def new_session(self, cwd):
        return "acp-test-1"

    async def prompt(
        self, session_id, text, on_update, on_permission=None, timeout=600, images=None
    ):
        if self.behavior == "timeout":
            raise asyncio.TimeoutError()
        on_update(
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "hello"},
            }
        )
        return "end_turn"

    def cancel(self, session_id):
        self.cancelled = True


class FakeAcpManager:
    supports_activity_guardian = True

    def __init__(self, behavior: str = "stream"):
        self.behavior = behavior
        self.recycled: list[dict] = []

    async def get(self, spec=None, home=None, cwd=None, **_kwargs):
        return FakeAcpProcess(self.behavior)

    async def recycle(self, spec=None, home=None, cwd=None, **kwargs):
        self.recycled.append(
            {
                "spec": spec,
                "home": home,
                "cwd": cwd,
                "master_chat_only": kwargs.get("master_chat_only", False),
                "cache_scope": kwargs.get("cache_scope"),
            }
        )

    async def shutdown(self):
        pass


def _app(tmp_path: Path, behavior: str = "stream"):
    app = create_app(
        {
            "database_path": str(tmp_path / "proxima.db"),
            "workspace_root": str(tmp_path / "workspace"),
            "projectctl_path": "/usr/bin/true",
            "seed_users": [{"username": "owner", "os_user": "owner"}],
            "start_worker": False,
        }
    )
    app.state.acp_manager = FakeAcpManager(behavior)
    return app


def _client(app) -> TestClient:
    client = TestClient(app)
    token = client.post("/auth/auto").json()["token"]
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client


def _container(client: TestClient, app, slug: str) -> tuple[dict, dict]:
    response = client.post("/api/projects", json={"slug": slug, "name": slug.title()})
    assert response.status_code == 201
    container = dict(
        app.state.db.execute(
            "SELECT * FROM projects WHERE slug = ?", (slug,)
        ).fetchone()
    )
    area = app.state.db.execute(
        "SELECT * FROM project_areas WHERE project_id = ? AND kind = 'ops'",
        (container["id"],),
    ).fetchone()
    return container, dict(area)


def _user_profile(app) -> tuple[dict, dict]:
    user = dict(app.state.db.execute("SELECT * FROM users ORDER BY id LIMIT 1").fetchone())
    profile = dict(
        app.state.db.execute(
            "SELECT * FROM profiles WHERE user_id = ? AND is_default = 1",
            (user["id"],),
        ).fetchone()
    )
    return user, profile


def _request(*, container_id: int, area_id: int, profile_id: int, key: str,
             dependencies: tuple[DependencyRequest, ...] = ()) -> TaskDelegationRequest:
    return TaskDelegationRequest(
        title=f"Task {key}",
        brief=f"Do {key}",
        container_id=container_id,
        area_id=area_id,
        profile_id=profile_id,
        execution_policy="guarded",
        idempotency_key=key,
        client_key=key,
        dependencies=dependencies,
        routing_mode="explicit",
        routing_reason="test",
    )


def _legacy_linear_task(app, user, profile, container, area, key: str) -> dict:
    """Plant an in-flight LINEAR Task the way the pre-conversion factory left one.

    The delegation service now always freezes a graph, so the drain-shim tests
    build their fixture by hand: keep the service rows (session, job,
    delegation ledger), drop the graph execution artifacts, and freeze a linear
    steps_state whose run lives on the job's own session.
    """
    task = app.state.task_delegation.create_and_start(
        user,
        _request(
            container_id=container["id"],
            area_id=area["id"],
            profile_id=profile["id"],
            key=key,
        ),
        connection=app.state.db,
    )
    db = app.state.db
    job_id = task.job["id"]
    job = db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    db.execute("DELETE FROM node_states WHERE job_id = ?", (job_id,))
    node_sessions = [
        row["id"]
        for row in db.execute(
            "SELECT id FROM sessions WHERE job_id = ? AND id != ?",
            (job_id, job["session_id"]),
        ).fetchall()
    ]
    for session_id in node_sessions:
        db.execute("DELETE FROM runs WHERE session_id = ?", (session_id,))
        db.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
    run_id = db.execute(
        "INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt) "
        "VALUES (?, ?, ?, ?, ?, 'queued', 'legacy linear step')",
        (job["session_id"], job["project_id"], user["id"], profile["id"], profile["runner_id"]),
    ).lastrowid
    steps_state = json.dumps(
        [
            {
                "id": "s1",
                "name": "Task",
                "instruction": f"Do {key}",
                "status": "running",
                "run_id": run_id,
                "output_summary": None,
                "started_at": None,
                "finished_at": None,
                "error": None,
            }
        ]
    )
    db.execute(
        "UPDATE jobs SET engine = 'linear', graph = NULL, steps_state = ? WHERE id = ?",
        (steps_state, job_id),
    )
    return task


def test_cancel_run_marks_plain_task_job_cancelled(tmp_path: Path):
    """K2: cancelling a run of a non-Master Task marks the job 'cancelled'
    (previously left 'running' until the reaper failed it), settles the
    delegation ledger, and the reaper leaves the cancelled job alone."""
    app = _app(tmp_path)
    client = _client(app)
    container, area = _container(client, app, "cancel-plain")
    user, profile = _user_profile(app)
    task = _legacy_linear_task(app, user, profile, container, area, "plain-cancel")
    job_id = task.job["id"]
    job = app.state.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert job["origin_master_session_id"] is None
    run = app.state.db.execute(
        "SELECT * FROM runs WHERE session_id = ? AND status = 'queued'",
        (job["session_id"],),
    ).fetchone()
    assert run is not None

    res = client.post(f"/api/runs/{run['id']}/cancel")

    assert res.status_code == 200
    job = app.state.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert job["status"] == "cancelled"
    run_row = app.state.db.execute(
        "SELECT status FROM runs WHERE id = ?", (run["id"],)
    ).fetchone()
    assert run_row["status"] == "cancelled"
    delegation = app.state.db.execute(
        "SELECT * FROM task_delegations WHERE job_id = ?", (job_id,)
    ).fetchone()
    assert delegation["start_requested"] == 0
    assert delegation["start_state"] == "failed"
    assert delegation["last_start_error"] == "Task cancelled by owner"
    # The orphan-job reaper must not rewrite an honest cancel as a stall.
    assert app.state.worker.reaper.reap_orphaned_jobs() == 0
    job = app.state.db.execute("SELECT status FROM jobs WHERE id = ?", (job_id,)).fetchone()
    assert job["status"] == "cancelled"


def test_cancel_run_gives_dependents_an_honest_cancelled_blocker(tmp_path: Path):
    """K2: dependents of a cancelled Task block on 'which cancelled', not a
    delayed 'which failed' from the reaper."""
    app = _app(tmp_path)
    client = _client(app)
    container, area = _container(client, app, "cancel-dep")
    user, profile = _user_profile(app)
    first = _legacy_linear_task(app, user, profile, container, area, "dep-parent")
    parent_id = first.job["id"]
    dependent = app.state.task_delegation.create_and_start(
        user,
        _request(
            container_id=container["id"],
            area_id=area["id"],
            profile_id=profile["id"],
            key="dep-child",
            dependencies=(DependencyRequest(task=parent_id),),
        ),
        start=False,
        connection=app.state.db,
    )
    parent = app.state.db.execute(
        "SELECT * FROM jobs WHERE id = ?", (parent_id,)
    ).fetchone()
    run = app.state.db.execute(
        "SELECT * FROM runs WHERE session_id = ? AND status = 'queued'",
        (parent["session_id"],),
    ).fetchone()

    res = client.post(f"/api/runs/{run['id']}/cancel")

    assert res.status_code == 200
    blocker = app.state.db.execute(
        "SELECT blocked_reason FROM jobs WHERE id = ?", (dependent.job["id"],)
    ).fetchone()["blocked_reason"]
    assert blocker is not None
    assert "which cancelled" in blocker


def test_reaper_skips_cancelled_jobs_but_fails_orphaned_running_ones(tmp_path: Path):
    """reap_orphaned_jobs only ever touches 'running' jobs: a cancelled job
    with no active run is left alone, a genuinely orphaned running job is
    still failed as stalled."""
    app = _app(tmp_path)
    client = _client(app)
    container, area = _container(client, app, "reaper")
    user, profile = _user_profile(app)
    cancelled = _legacy_linear_task(app, user, profile, container, area, "reaper-cancelled")
    orphaned = _legacy_linear_task(app, user, profile, container, area, "reaper-orphaned")
    # No active runs anywhere; one job cancelled by the owner, one still 'running'.
    app.state.db.execute("UPDATE runs SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP")
    app.state.db.execute(
        "UPDATE jobs SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP WHERE id = ?",
        (cancelled.job["id"],),
    )

    failed = app.state.worker.reaper.reap_orphaned_jobs()

    assert failed == 1
    assert (
        app.state.db.execute(
            "SELECT status FROM jobs WHERE id = ?", (cancelled.job["id"],)
        ).fetchone()["status"]
        == "cancelled"
    )
    assert (
        app.state.db.execute(
            "SELECT status FROM jobs WHERE id = ?", (orphaned.job["id"],)
        ).fetchone()["status"]
        == "failed"
    )


def test_worker_cancel_recycles_the_runner_process(tmp_path: Path):
    """K1: worker.cancel sends session/cancel AND recycles the cached process
    with the exact cache key (cache_scope included), so a wedged agent stops
    and the next run doesn't reuse a busy process."""
    app = _app(tmp_path)
    spec = runner_spec("hermes")
    proc = FakeAcpProcess()
    app.state.worker.active_runs[7] = (
        proc,
        "acp-sid",
        (spec, "/home/agent", "/work/dir", False, "7"),
    )

    async def scenario():
        app.state.worker.cancel(7)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(scenario())

    assert proc.cancelled, "session/cancel was not sent"
    assert app.state.acp_manager.recycled == [
        {
            "spec": spec,
            "home": "/home/agent",
            "cwd": "/work/dir",
            "master_chat_only": False,
            "cache_scope": "7",
        }
    ], "cancel must recycle with the exact cache key, cache_scope included"


def test_timed_out_guarded_run_recycles_with_its_cache_scope(tmp_path: Path):
    """C10: guarded runs are cached under cache_scope=str(run_id); the timeout
    recycle must use the same key or the pop misses and the wedged process
    stays cached."""
    app = _app(tmp_path, behavior="timeout")
    client = _client(app)
    container, _area = _container(client, app, "guarded-timeout")
    session = client.post(
        "/api/sessions", json={"title": "t", "project_slug": container["slug"]}
    ).json()
    run_id = client.post(
        f"/api/sessions/{session['id']}/runs", json={"message": "hi"}
    ).json()["run_id"]
    run = app.state.worker.claim_run()
    assert run and run["id"] == run_id

    asyncio.run(app.state.worker.execute_run(run))

    scoped = [
        r for r in app.state.acp_manager.recycled if r["cache_scope"] == str(run_id)
    ]
    assert scoped, (
        f"timeout recycle missed the guarded cache key; got "
        f"{app.state.acp_manager.recycled}"
    )


def test_timeout_reason_names_the_actual_runner(tmp_path: Path, monkeypatch):
    """C11: the timeout reason comes from the runner spec's display_name, not
    a hardcoded runner name."""
    import proxima_api.worker as worker_mod

    spec = replace(runner_spec("hermes"), display_name="Test Runner")
    monkeypatch.setattr(worker_mod, "runner_spec", lambda _runner_id: spec)
    app = _app(tmp_path, behavior="timeout")
    client = _client(app)
    session = client.post("/api/sessions", json={"title": "t"}).json()
    run_id = client.post(
        f"/api/sessions/{session['id']}/runs", json={"message": "hi"}
    ).json()["run_id"]
    run = app.state.worker.claim_run()

    asyncio.run(app.state.worker.execute_run(run))

    error = client.get(f"/api/runs/{run_id}").json()["error"]
    assert error == "Test Runner runner timed out"
