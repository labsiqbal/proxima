from __future__ import annotations

import json

from fastapi.testclient import TestClient

from proxima_api import workflows as wf
from proxima_api.main import create_app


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


def _client(app):
    c = TestClient(app)
    tok = c.post("/auth/auto").json()["token"]
    c.headers.update({"Authorization": f"Bearer {tok}"})
    return c


def _latest_node_run(app):
    """The most recent graph-node run — node runs live on per-node sessions."""
    return dict(app.state.db.execute(
        "SELECT * FROM runs WHERE kind='wf_node' ORDER BY id DESC LIMIT 1"
    ).fetchone())


def _finish_node_run(app, answer):
    run = _latest_node_run(app)
    app.state.db.execute(
        "UPDATE runs SET status='completed', finished_at=CURRENT_TIMESTAMP WHERE id=?",
        (run["id"],),
    )
    app.state.worker._advance_job(run, answer)


def _job_graph(app, job_id):
    row = app.state.db.execute("SELECT graph FROM jobs WHERE id=?", (job_id,)).fetchone()
    return json.loads(row["graph"])


def _node_id(app, job_id, name):
    graph = _job_graph(app, job_id)
    return next(n["id"] for n in graph["nodes"] if n.get("name") == name)


def _node_state(app, job_id, node_id):
    return dict(app.state.db.execute(
        "SELECT * FROM node_states WHERE job_id=? AND node_id=?", (job_id, node_id)
    ).fetchone())


def _plant_linear_job(app, job, steps_state, *, status="running", current_step_idx=0):
    """Rewire a freshly created job into an in-flight LINEAR job — the shape
    the pre-conversion factory left behind (drain shim)."""
    db = app.state.db
    db.execute("DELETE FROM node_states WHERE job_id = ?", (job["id"],))
    db.execute(
        "UPDATE jobs SET engine='linear', graph=NULL, status=?, "
        "started_at=CURRENT_TIMESTAMP, current_step_idx=?, steps_state=? WHERE id=?",
        (status, current_step_idx, json.dumps(steps_state), job["id"]),
    )


# --- unit: substitution + rules + skills in the prompt ---


def test_substitute_fills_known_and_keeps_unknown():
    assert wf.substitute("topic {{topic}} kw {{kw}}", {"topic": "cats"}) == "topic cats kw {{kw}}"


def test_prompt_injects_inputs_rules_and_skills():
    s = wf.normalize_step({
        "name": "Draft", "instruction": "write about {{topic}}",
        "expected_output": "article on {{topic}}", "rules": "exactly 3 links",
        "skill_ids": ["firecrawl"],
    })
    p = wf.build_step_prompt(s, 0, 2, {"topic": "cats"})
    assert "write about cats" in p
    assert "article on cats" in p
    assert "RULES (must follow exactly):\nexactly 3 links" in p
    assert "firecrawl" in p


# --- inputs persisted on the workflow ---


def test_workflow_stores_inputs(tmp_path):
    c = _client(_app(tmp_path))
    w = c.post("/api/workflows", json={
        "name": "SEO", "steps": [{"name": "A", "instruction": "do {{topic}}"}],
        "inputs": [{"id": "topic", "label": "Topic", "kind": "text", "required": True}],
    }).json()
    assert w["inputs"][0]["id"] == "topic"
    # Graph conversion carries the intake form onto the trigger node.
    trigger = next(n for n in w["graph"]["nodes"] if n.get("type") == "trigger")
    assert trigger["inputs"][0]["label"] == "Topic"
    assert trigger["inputs"][0]["required"] is True


# --- review gate: pause mid-plan, resume on approve ---


def test_review_gate_pauses_then_resumes(tmp_path):
    app = _app(tmp_path)
    c = _client(app)
    wid = c.post("/api/workflows", json={"name": "W", "steps": [
        {"name": "A", "instruction": "a"},
        {"name": "B", "instruction": "b", "review_required": True},
        {"name": "C", "instruction": "c"},
    ]}).json()["id"]
    job = c.post("/api/jobs", json={"workflow_id": wid}).json()
    jid = job["id"]
    node_a = _node_id(app, jid, "A")
    node_b = _node_id(app, jid, "B")
    node_c = _node_id(app, jid, "C")
    c.post(f"/api/jobs/{jid}/start")

    # node A completes -> no gate -> node B runs
    _finish_node_run(app, "out a")
    j = c.get(f"/api/jobs/{jid}").json()
    assert j["status"] == "running"
    assert _node_state(app, jid, node_a)["status"] == "done"
    assert _node_state(app, jid, node_b)["status"] == "running"

    # node B completes -> review_required -> PAUSE (does not start node C)
    _finish_node_run(app, "out b")
    j = c.get(f"/api/jobs/{jid}").json()
    assert j["status"] == "review"
    assert _node_state(app, jid, node_b)["status"] == "review"
    assert _node_state(app, jid, node_c)["status"] == "pending"  # NOT started

    # approve the gated node -> resume with node C
    approved = c.post(f"/api/graph/jobs/{jid}/nodes/{node_b}/approve")
    assert approved.status_code == 200, approved.text
    j = c.get(f"/api/jobs/{jid}").json()
    assert j["status"] == "running"
    assert _node_state(app, jid, node_b)["status"] == "done"
    assert _node_state(app, jid, node_c)["status"] == "running"

    # node C completes -> last -> final review -> approve -> done
    _finish_node_run(app, "out c")
    assert c.get(f"/api/jobs/{jid}").json()["status"] == "review"
    assert c.post(f"/api/jobs/{jid}/approve").json()["status"] == "done"


def test_approve_edit_and_continue_replaces_output(tmp_path):
    # Drain shim: edit-and-continue is linear mid-gate machinery, so the
    # fixture plants the in-flight linear shape the factory no longer writes.
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "draft then polish"}}).json()
    _plant_linear_job(
        app,
        job,
        [
            {"id": "s1", "name": "A", "instruction": "a", "status": "done",
             "run_id": None, "output_summary": "rough draft", "started_at": None,
             "finished_at": None, "error": None, "review_required": True},
            {"id": "s2", "name": "B", "instruction": "b", "status": "queued",
             "run_id": None, "output_summary": None, "started_at": None,
             "finished_at": None, "error": None},
        ],
        status="review",
        current_step_idx=0,
    )
    j = c.post(f"/api/jobs/{job['id']}/approve", json={"edited_output": "polished draft"}).json()
    assert j["steps_state"][0]["output_summary"] == "polished draft"
    assert j["status"] == "running"  # resumed to step B
    assert j["steps_state"][1]["status"] == "running"


def test_failed_step_fails_job(tmp_path):
    # Drain shim: a linear step failing terminally fails the whole job.
    app = _app(tmp_path)
    c = _client(app)
    job = c.post("/api/jobs", json={"input": {"brief": "two steps"}}).json()
    _plant_linear_job(
        app,
        job,
        [
            {"id": "s1", "name": "A", "instruction": "a", "status": "running",
             "run_id": None, "output_summary": None, "started_at": None,
             "finished_at": None, "error": None},
            {"id": "s2", "name": "B", "instruction": "b", "status": "queued",
             "run_id": None, "output_summary": None, "started_at": None,
             "finished_at": None, "error": None},
        ],
    )
    app.state.worker._fail_job(job["session_id"], "boom")
    j = c.get(f"/api/jobs/{job['id']}").json()
    assert j["status"] == "failed"
    assert j["steps_state"][0]["status"] == "failed"
    assert "boom" in (j["steps_state"][0]["error"] or "")
