from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from proxima_api.main import create_app
from proxima_api.routes import work as work_routes


def _app(tmp_path):
    return create_app(
        {
            "database_path": str(tmp_path / "proxima.db"),
            "workspace_root": str(tmp_path / "ws"),
            "projectctl_path": "/usr/bin/true",
            "seed_users": [{"username": "bob", "os_user": "bob"}],
            "start_worker": False,
        }
    )


def _client(app, **kwargs):
    c = TestClient(app, **kwargs)
    tok = c.post("/auth/auto").json()["token"]
    c.headers.update({"Authorization": f"Bearer {tok}"})
    return c


def _make_workflow(c, steps):
    return c.post("/api/workflows", json={"name": "W", "steps": steps}).json()["id"]


def _latest_run(app, session_id):
    row = app.state.db.execute(
        "SELECT * FROM runs WHERE session_id = ? ORDER BY id DESC LIMIT 1", (session_id,)
    ).fetchone()
    return dict(row) if row else None


def _latest_node_run(app):
    """The most recent graph-node run (kind 'wf_node') — node runs live on
    per-node sessions, not on the job's own session."""
    row = app.state.db.execute(
        "SELECT * FROM runs WHERE kind = 'wf_node' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return dict(row) if row else None


def _job_graph(app, job_id):
    row = app.state.db.execute("SELECT graph FROM jobs WHERE id = ?", (job_id,)).fetchone()
    return json.loads(row["graph"])


def _node_states(app, job_id):
    return {
        r["node_id"]: dict(r)
        for r in app.state.db.execute(
            "SELECT * FROM node_states WHERE job_id = ?", (job_id,)
        ).fetchall()
    }


def _agent_node_id(app, job_id):
    graph = _job_graph(app, job_id)
    agents = [n["id"] for n in graph["nodes"] if n.get("type") == "agent"]
    assert len(agents) == 1
    return agents[0]


def _finish_node_run(app, answer):
    """Complete the latest node run and push its answer through the worker's
    advance path, exactly as a finished runner turn would."""
    run = _latest_node_run(app)
    app.state.db.execute(
        "UPDATE runs SET status='completed', finished_at=CURRENT_TIMESTAMP WHERE id=?",
        (run["id"],),
    )
    app.state.worker._advance_job(run, answer)


def _plant_linear_job(app, job, steps_state, *, status="running", current_step_idx=0):
    """Rewire a freshly created job into an in-flight LINEAR job, the shape the
    pre-conversion factory left behind (drain shim): no graph, no node_states,
    a frozen steps_state on the job row."""
    db = app.state.db
    db.execute("DELETE FROM node_states WHERE job_id = ?", (job["id"],))
    db.execute(
        "UPDATE jobs SET engine='linear', graph=NULL, status=?, "
        "started_at=CURRENT_TIMESTAMP, current_step_idx=?, steps_state=? WHERE id=?",
        (status, current_step_idx, json.dumps(steps_state), job["id"]),
    )


def test_create_job_from_workflow_snapshots_steps(tmp_path):
    app = _app(tmp_path)
    c = _client(app)
    wid = _make_workflow(c, [{"name": "A", "instruction": "do a"}, {"name": "B", "instruction": "do b"}])
    job = c.post("/api/jobs", json={"workflow_id": wid, "input": {"brief": "make X"}}).json()
    assert job["status"] == "queued"
    assert job["engine"] == "graph"
    graph = _job_graph(app, job["id"])
    agents = [n for n in graph["nodes"] if n.get("type") == "agent"]
    assert [n["name"] for n in agents] == ["A", "B"]
    states = _node_states(app, job["id"])
    assert len(states) == 3  # trigger + A + B
    assert all(s["status"] == "pending" for s in states.values())
    assert job["session_id"]


def test_create_job_freezes_graph_with_trigger_inputs(tmp_path):
    # The linear snapshot substituted {{var}} into each step at create time; a
    # graph job freezes the recipe as authored and carries the run input on the
    # trigger node instead — substitution happens per node at dispatch.
    app = _app(tmp_path)
    c = _client(app)
    wid = c.post("/api/workflows", json={
        "name": "W",
        "steps": [{"name": "A", "instruction": "do {{topic}}", "expected_output": "summary for {{topic}}", "rules": "mention {{topic}}"}],
        "inputs": [{"id": "topic", "label": "Topic", "kind": "text", "required": True}],
    }).json()["id"]
    job = c.post("/api/jobs", json={"workflow_id": wid, "input": {"topic": "launch plan"}}).json()
    graph = _job_graph(app, job["id"])
    agent = next(n for n in graph["nodes"] if n.get("type") == "agent")
    assert agent["instruction"] == "do {{topic}}"
    assert agent["expected_output"] == "summary for {{topic}}"
    assert agent["rules"] == "mention {{topic}}"
    trigger = next(n for n in graph["nodes"] if n.get("type") == "trigger")
    assert [i["id"] for i in trigger["inputs"]] == ["topic"]
    assert json.loads(
        app.state.db.execute("SELECT input FROM jobs WHERE id = ?", (job["id"],)).fetchone()["input"]
    ) == {"topic": "launch plan"}


def test_create_adhoc_job_single_agent_node(tmp_path):
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "just do this"}}).json()
    assert job["workflow_id"] is None
    assert job["engine"] == "graph"
    assert job["steps_state"] == []
    graph = _job_graph(app, job["id"])
    agents = [n for n in graph["nodes"] if n.get("type") == "agent"]
    assert len(agents) == 1
    assert agents[0]["instruction"] == "just do this"


def test_executor_advances_nodes_then_review(tmp_path):
    app = _app(tmp_path)
    c = _client(app)
    wid = _make_workflow(c, [{"name": "A", "instruction": "do a"}, {"name": "B", "instruction": "do b"}])
    job = c.post("/api/jobs", json={"workflow_id": wid}).json()
    jid = job["id"]
    graph = _job_graph(app, jid)
    node_a, node_b = [n["id"] for n in graph["nodes"] if n.get("type") == "agent"]

    assert c.post(f"/api/jobs/{jid}/start").status_code == 200
    j = c.get(f"/api/jobs/{jid}").json()
    assert j["status"] == "running"
    assert _node_states(app, jid)[node_a]["status"] == "running"

    # simulate the worker completing node A -> node B dispatches
    _finish_node_run(app, "keywords found")
    j = c.get(f"/api/jobs/{jid}").json()
    states = _node_states(app, jid)
    assert states[node_a]["status"] == "done"
    assert json.loads(states[node_a]["output"]) == "keywords found"
    assert states[node_b]["status"] == "running"

    # complete node B -> last node -> final review
    _finish_node_run(app, "draft done")
    j = c.get(f"/api/jobs/{jid}").json()
    assert _node_states(app, jid)[node_b]["status"] == "done"
    assert j["status"] == "review"


def test_jobs_list_serves_linear_history_only(tmp_path):
    # New jobs are graph jobs: they surface via /api/graph/jobs and are
    # excluded from the classic linear list BY DESIGN (drain window).
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "x"}}).json()
    res = c.get("/api/jobs").json()
    assert res["total"] == 0 and res["items"] == []
    graph_items = c.get("/api/graph/jobs").json()["items"]
    assert any(it["id"] == job["id"] for it in graph_items)

    # force to review, then approve -> done (the final-approval door is
    # engine-agnostic: it settles the job row, not the step list)
    app.state.db.execute("UPDATE jobs SET status='review' WHERE id=?", (job["id"],))
    approved = c.post(f"/api/jobs/{job['id']}/approve").json()
    assert approved["status"] == "done"


def test_jobs_list_filters_by_effective_status(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    job = client.post(
        "/api/jobs",
        json={"input": {"brief": "surface the failed step"}},
    ).json()
    # Drain-shim fixture: the failed-step run projection is a linear history
    # concern, so plant the in-flight linear shape the factory no longer writes.
    _plant_linear_job(
        app,
        job,
        [{
            "id": "s1", "name": "Task", "instruction": "surface the failed step",
            "status": "failed", "run_id": None, "output_summary": None,
            "started_at": None, "finished_at": None, "error": "boom",
        }],
        status="review",
    )

    failed = client.get("/api/jobs?status=failed").json()
    review = client.get("/api/jobs?status=review").json()

    assert [item["id"] for item in failed["items"]] == [job["id"]]
    assert failed["items"][0]["run_projection"]["status"] == "failed"
    assert failed["total"] == 1
    assert review["items"] == []
    assert review["total"] == 0


def test_final_approval_rolls_back_when_task_invalidation_cannot_commit(
    tmp_path, monkeypatch
):
    app = _app(tmp_path)
    client = _client(app)
    job = client.post("/api/jobs", json={"input": {"brief": "x"}}).json()
    app.state.db.execute(
        "UPDATE jobs SET status = 'review' WHERE id = ?",
        (job["id"],),
    )

    def fail_invalidation(*_args, **_kwargs):
        raise RuntimeError("invalidation unavailable")

    monkeypatch.setattr(work_routes, "append_task_update", fail_invalidation)

    with pytest.raises(RuntimeError, match="invalidation unavailable"):
        client.post(f"/api/jobs/{job['id']}/approve")

    row = app.state.db.execute(
        "SELECT status, finished_at FROM jobs WHERE id = ?", (job["id"],)
    ).fetchone()
    assert dict(row) == {"status": "review", "finished_at": None}


def test_new_job_defaults_to_graph_engine(tmp_path):
    # ADR-0001 convergence: every new job is engine='graph' with a frozen
    # graph; 'linear' survives only as the drain shim for in-flight jobs.
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "x"}}).json()
    row = app.state.db.execute("SELECT engine, graph, steps_state FROM jobs WHERE id = ?", (job["id"],)).fetchone()
    assert row["engine"] == "graph"
    assert row["graph"] is not None
    assert row["steps_state"] == "[]"


def test_graph_jobs_are_hidden_from_the_linear_activity_list(tmp_path):
    # The classic Activity list serves linear history only: a legacy linear row
    # (planted — the factory no longer writes them) shows up, a graph job does not.
    app = _app(tmp_path)
    c = _client(app)
    graph_job = c.post("/api/jobs", json={"input": {"brief": "graph one"}}).json()
    app.state.db.execute(
        "INSERT INTO jobs(title, status, engine, steps_state, created_by) VALUES ('linear one','queued','linear','[]',?)",
        (graph_job["created_by"],),
    )
    items = c.get("/api/jobs").json()["items"]
    titles = {it["title"] for it in items}
    assert "linear one" in titles
    assert graph_job["id"] not in {it["id"] for it in items}


def test_jobs_list_filters_by_project_slug(tmp_path):
    # Project-scoped jobs are graph jobs now: the linear list stays empty for
    # both projects (it is legacy/history only) and the jobs surface through
    # /api/graph/jobs with the same project filter.
    app = _app(tmp_path)
    c = _client(app)
    assert c.post("/api/projects", json={"slug": "alpha", "name": "Alpha"}).status_code == 201
    assert c.post("/api/projects", json={"slug": "beta", "name": "Beta"}).status_code == 201
    ja = c.post("/api/jobs", json={"project_slug": "alpha", "input": {"brief": "alpha job"}}).json()
    jb = c.post("/api/jobs", json={"project_slug": "beta", "input": {"brief": "beta job"}}).json()

    assert c.get("/api/jobs?project_slug=alpha").json()["items"] == []
    assert c.get("/api/jobs?project_slug=beta").json()["items"] == []

    alpha = c.get("/api/graph/jobs?project_slug=alpha").json()["items"]
    beta = c.get("/api/graph/jobs?project_slug=beta").json()["items"]

    assert [j["id"] for j in alpha] == [ja["id"]]
    assert [j["id"] for j in beta] == [jb["id"]]


def test_delete_started_job_cancels_run_before_session_cleanup(tmp_path):
    app = _app(tmp_path)
    c = _client(app)
    wid = _make_workflow(c, [{"name": "A", "instruction": "do a"}])
    job = c.post("/api/jobs", json={"workflow_id": wid}).json()
    assert c.post(f"/api/jobs/{job['id']}/start").status_code == 200
    # The graph node run lives on its own per-node session.
    run = _latest_node_run(app)
    run_id, session_id = run["id"], run["session_id"]

    assert c.delete(f"/api/jobs/{job['id']}").status_code == 200
    assert app.state.db.execute("SELECT 1 FROM jobs WHERE id = ?", (job["id"],)).fetchone() is None
    assert app.state.db.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone() is None
    assert app.state.db.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone() is None
    # A worker callback that arrives after the session has been deleted should no-op,
    # not raise a FK error that keeps the worker noisy/stuck.
    app.state.worker.add_event(run_id, session_id, None, "message.delta", {"text": "late"})


def test_delete_job_preserves_recovery_source_identity(tmp_path):
    app = _app(tmp_path)
    c = _client(app)
    job = c.post(
        "/api/jobs",
        json={"input": {"brief": "recoverable"}},
    ).json()
    job_id = int(job["id"])
    task_session_id = int(job["session_id"])
    owner_id = int(
        app.state.db.execute(
            "SELECT owner_user_id FROM sessions WHERE id = ?",
            (task_session_id,),
        ).fetchone()[0]
    )
    # One Master session per owner: startup already provisions it while the
    # feature is on, so adopt that row instead of inserting a second one.
    existing_master = app.state.db.execute(
        "SELECT id FROM sessions WHERE owner_user_id = ? AND mode = 'master'",
        (owner_id,),
    ).fetchone()
    master_session_id = int(
        existing_master[0]
        if existing_master
        else app.state.db.execute(
            "INSERT INTO sessions(title, owner_user_id, mode) "
            "VALUES ('Master', ?, 'master')",
            (owner_id,),
        ).lastrowid
    )
    app.state.db.execute(
        "UPDATE jobs SET origin_master_session_id = ? WHERE id = ?",
        (master_session_id, job_id),
    )
    source_ids: list[tuple[int, int]] = []
    for seq in (1, 2):
        task_event_id = int(
            app.state.db.execute(
                "INSERT INTO events(session_id, seq, type, payload) "
                "VALUES (?, ?, 'job.update', '{}')",
                (task_session_id, seq),
            ).lastrowid
        )
        outbox_id = int(
            app.state.db.execute(
                "INSERT INTO task_recovery_outbox("
                "job_id, task_event_id, recovery_json, master_session_id"
                ") VALUES (?, ?, ?, ?)",
                (
                    job_id,
                    task_event_id,
                    json.dumps({"checkpoint_id": seq}),
                    master_session_id,
                ),
            ).lastrowid
        )
        source_ids.append((outbox_id, task_event_id))

    assert c.delete(f"/api/jobs/{job_id}").status_code == 200
    assert dict(
        app.state.db.execute(
            "SELECT job_id, task_session_id, master_session_id, "
            "first_task_event_id, last_task_event_id, "
            "first_recovery_outbox_id, last_recovery_outbox_id, "
            "capture_source, deletion_source "
            "FROM task_recovery_history_tombstones WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    ) == {
        "job_id": job_id,
        "task_session_id": task_session_id,
        "master_session_id": master_session_id,
        "first_task_event_id": min(pair[1] for pair in source_ids),
        "last_task_event_id": max(pair[1] for pair in source_ids),
        "first_recovery_outbox_id": min(pair[0] for pair in source_ids),
        "last_recovery_outbox_id": max(pair[0] for pair in source_ids),
        "capture_source": "session",
        "deletion_source": "task_event",
    }
    assert [
        tuple(row)
        for row in app.state.db.execute(
            "SELECT recovery_outbox_id, task_event_id, "
            "task_session_id, master_session_id "
            "FROM task_recovery_source_history "
            "WHERE job_id = ? ORDER BY recovery_outbox_id",
            (job_id,),
        ).fetchall()
    ] == [
        (
            outbox_id,
            task_event_id,
            task_session_id,
            master_session_id,
        )
        for outbox_id, task_event_id in source_ids
    ]
    assert app.state.db.execute(
        "SELECT 1 FROM jobs WHERE id = ?",
        (job_id,),
    ).fetchone() is None
    assert app.state.db.execute(
        "SELECT 1 FROM sessions WHERE id = ?",
        (task_session_id,),
    ).fetchone() is None
    assert app.state.db.execute(
        "SELECT 1 FROM sessions WHERE id = ?",
        (master_session_id,),
    ).fetchone() is not None
    assert app.state.db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_start_job_rollback_keeps_job_queued_when_run_enqueue_fails(tmp_path):
    app = _app(tmp_path)
    c = _client(app, raise_server_exceptions=False)
    job = c.post("/api/jobs", json={"input": {"brief": "fragile"}}).json()
    # Simulate a stale/broken job row whose session disappeared before Start.
    app.state.db.execute("UPDATE jobs SET session_id = NULL WHERE id = ?", (job["id"],))

    res = c.post(f"/api/jobs/{job['id']}/start")
    assert res.status_code == 409
    assert res.json()["detail"] == "job session missing"
    refreshed = c.get(f"/api/jobs/{job['id']}").json()
    assert refreshed["status"] == "queued"
    assert all(s["status"] == "pending" for s in _node_states(app, job["id"]).values())
    assert app.state.db.execute("SELECT 1 FROM runs WHERE prompt = 'fragile'").fetchone() is None


def test_approve_job_rollback_keeps_job_in_review_when_run_enqueue_fails(tmp_path):
    # Drain shim: the mid-gate approve (review -> resume next step) is linear
    # machinery, so the fixture plants the in-flight linear shape.
    app = _app(tmp_path)
    c = _client(app, raise_server_exceptions=False)
    job = c.post("/api/jobs", json={"input": {"brief": "gated"}}).json()
    _plant_linear_job(
        app,
        job,
        [
            {"id": "s1", "name": "A", "instruction": "do a", "status": "done",
             "run_id": None, "output_summary": "out a", "started_at": None,
             "finished_at": None, "error": None, "review_required": True},
            {"id": "s2", "name": "B", "instruction": "do b", "status": "queued",
             "run_id": None, "output_summary": None, "started_at": None,
             "finished_at": None, "error": None},
        ],
        status="review",
        current_step_idx=0,
    )
    # Simulate session cleanup racing before Approve resumes the next step.
    app.state.db.execute("UPDATE jobs SET session_id = NULL WHERE id = ?", (job["id"],))

    res = c.post(f"/api/jobs/{job['id']}/approve")
    assert res.status_code == 409
    assert res.json()["detail"] == "job session missing"
    refreshed = c.get(f"/api/jobs/{job['id']}").json()
    assert refreshed["status"] == "review"
    assert refreshed["current_step_idx"] == 0
    assert refreshed["steps_state"][1]["status"] == "queued"


def test_worker_reaps_running_job_without_active_run(tmp_path):
    # Drain shim: the reaper's linear branch fails an in-flight linear job
    # whose step run vanished.
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "orphaned"}}).json()
    _plant_linear_job(
        app,
        job,
        [{"id": "s1", "name": "Task", "instruction": "orphaned", "status": "running",
          "run_id": None, "output_summary": None, "started_at": None,
          "finished_at": None, "error": None}],
    )

    app.state.worker.reap_orphaned_jobs()

    refreshed = c.get(f"/api/jobs/{job['id']}").json()
    assert refreshed["status"] == "failed"
    assert refreshed["steps_state"][0]["status"] == "failed"
    assert refreshed["steps_state"][0]["error"] == "Job stalled (no active run)"


def test_worker_does_not_reap_running_job_with_queued_run(tmp_path):
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "queued run"}}).json()
    c.post(f"/api/jobs/{job['id']}/start")

    app.state.worker.reap_orphaned_jobs()

    refreshed = c.get(f"/api/jobs/{job['id']}").json()
    assert refreshed["status"] == "running"
    states = _node_states(app, job["id"])
    assert any(s["status"] == "running" and s["run_id"] for s in states.values())


def test_startup_reaps_orphaned_running_job(tmp_path):
    db_path = tmp_path / "proxima.db"
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "restart orphan"}}).json()
    # Drain-shim fixture: an in-flight linear job abandoned mid-run.
    _plant_linear_job(
        app,
        job,
        [{"id": "s1", "name": "Task", "instruction": "restart orphan", "status": "running",
          "run_id": None, "output_summary": None, "started_at": None,
          "finished_at": None, "error": None}],
    )
    app.state.db.close()
    app.state.worker_db.close()

    restarted = create_app(
        {
            "database_path": str(db_path),
            "workspace_root": str(tmp_path / "ws"),
            "projectctl_path": "/usr/bin/true",
            "seed_users": [{"username": "bob", "os_user": "bob"}],
            "start_worker": False,
        }
    )
    with TestClient(restarted) as rc:
        tok = rc.post("/auth/auto").json()["token"]
        rc.headers.update({"Authorization": f"Bearer {tok}"})
        refreshed = rc.get(f"/api/jobs/{job['id']}").json()

    assert refreshed["status"] == "failed"
    assert refreshed["steps_state"][0]["error"] == "Job stalled (no active run)"


def test_archive_old_jobs_helper(tmp_path):
    import sqlite3
    from proxima_api import db as dbmod
    from proxima_api.main import archive_old_jobs

    conn = sqlite3.connect(tmp_path / "h.db")
    conn.row_factory = sqlite3.Row
    dbmod.init_db(conn)
    conn.execute(
        "INSERT INTO jobs(title, status, created_at) VALUES ('old', 'done', datetime('now','-40 days'))"
    )
    conn.execute("INSERT INTO jobs(title, status) VALUES ('new', 'done')")
    conn.commit()
    n = archive_old_jobs(conn, days=30)
    assert n == 1
    archived = {r["title"] for r in conn.execute("SELECT title FROM jobs WHERE archived_at IS NOT NULL")}
    assert archived == {"old"}


def test_delete_job_after_a_restart_when_a_tombstone_already_exists(tmp_path):
    """#149: DELETE /api/jobs/{id} returned 500 on any restarted install.

    Deleting a Task upserts its recovery tombstone. A Task whose tombstone was
    already captured earlier (the recovery path, ``deletion_source='task_event'``)
    takes the upsert's DO UPDATE branch, which only the *identity*-scoped
    tombstone guard allows. Booting the app a second time is what used to
    re-install an older, blanket guard over the migrated one, so the delete
    aborted -- reproduced here by building the app twice on the same database.
    """
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "plan"}}).json()
    job_id = int(job["id"])
    app.state.db.execute(
        "INSERT INTO task_recovery_history_tombstones("
        "job_id, task_session_id, capture_source, deletion_source"
        ") VALUES (?, ?, 'session', 'task_event')",
        (job_id, int(job["session_id"])),
    )

    restarted = _app(tmp_path)
    restarted_client = _client(restarted)

    assert restarted_client.delete(f"/api/jobs/{job_id}").status_code == 200
    assert (
        restarted.state.db.execute(
            "SELECT 1 FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        is None
    )
    assert (
        restarted.state.db.execute(
            "SELECT deletion_source FROM task_recovery_history_tombstones "
            "WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        == "task_event"
    )
