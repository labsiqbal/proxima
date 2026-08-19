"""Plan-approval gate (model 2: chat -> spec+tickets -> approve -> run).

A graph job created as a fresh draft only runs after the owner approves the
plan exactly as stored (frozen graph + spec, hash-bound). Template runs and
scheduler spawns are exempt by origin. Any accepted edit after the approval
makes it stale.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient

from proxima_api import workflows as wf
from proxima_api.graph import normalize_graph
from proxima_api.graph_executor import build_node_prompt
from proxima_api.main import create_app
from proxima_api.scheduler import _spawn_scheduled_job


def _app(tmp_path, **overrides):
    config = {
        "database_path": str(tmp_path / "proxima.db"),
        "workspace_root": str(tmp_path / "ws"),
        "projectctl_path": "/usr/bin/true",
        "seed_users": [{"username": "bob", "os_user": "bob"}],
        "start_worker": False,
    }
    config.update(overrides)
    return create_app(config)


def _client(app) -> TestClient:
    client = TestClient(app)
    token = client.post("/auth/auto").json()["token"]
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client


def _chain_graph() -> dict[str, Any]:
    return {
        "nodes": [
            {"id": "a", "name": "A", "instruction": "produce A"},
            {"id": "b", "name": "B", "instruction": "produce B", "depends_on": ["a"]},
        ]
    }


def _create(client: TestClient, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "title": "Graph plan",
        "graph": _chain_graph(),
        "input": {"brief": "launch"},
    }
    body.update(extra)
    response = client.post("/api/graph/jobs", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _approve(client: TestClient, job_id: int) -> dict[str, Any]:
    response = client.post(f"/api/graph/jobs/{job_id}/approve-plan")
    assert response.status_code == 200, response.text
    return response.json()


def test_approve_then_start_runs(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    job = _create(client)

    approved = _approve(client, job["id"])
    assert approved["plan_approved_at"]
    assert approved["plan_approved_hash"]

    started = client.post(f"/api/graph/jobs/{job['id']}/start")
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "running"


def test_start_without_approval_is_refused(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    job = _create(client)

    refused = client.post(f"/api/graph/jobs/{job['id']}/start")

    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "plan_not_approved"
    assert detail["next_step"]
    # The refusal changed nothing: the plan is still queued and unstarted.
    assert client.get(f"/api/graph/jobs/{job['id']}").json()["status"] == "queued"


def test_edit_graph_after_approval_is_stale_until_reapproved(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    job = _create(client)
    _approve(client, job["id"])

    edited = client.patch(
        f"/api/graph/jobs/{job['id']}/graph",
        json={
            "graph": {
                "nodes": [
                    {"id": "a", "name": "A", "instruction": "produce A"},
                    {"id": "c", "name": "C", "instruction": "produce C", "depends_on": ["a"]},
                ]
            }
        },
    )
    assert edited.status_code == 200, edited.text

    stale = client.post(f"/api/graph/jobs/{job['id']}/start")
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "plan_approval_stale"

    _approve(client, job["id"])
    started = client.post(f"/api/graph/jobs/{job['id']}/start")
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "running"


def test_edit_spec_after_approval_is_stale(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    job = _create(client, spec_markdown="# Spec\n\nBuild the thing.")
    _approve(client, job["id"])

    edited = client.patch(
        f"/api/graph/jobs/{job['id']}/graph",
        json={"spec_markdown": "# Spec\n\nBuild the other thing."},
    )
    assert edited.status_code == 200, edited.text
    assert edited.json()["spec_markdown"] == "# Spec\n\nBuild the other thing."

    stale = client.post(f"/api/graph/jobs/{job['id']}/start")
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "plan_approval_stale"


def test_approve_plan_requires_a_queued_plan(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    job = _create(client)
    _approve(client, job["id"])
    assert client.post(f"/api/graph/jobs/{job['id']}/start").status_code == 200

    refused = client.post(f"/api/graph/jobs/{job['id']}/approve-plan")
    assert refused.status_code == 409

    missing = client.post("/api/graph/jobs/999999/approve-plan")
    assert missing.status_code == 404


def _save_template(client: TestClient, job_id: int) -> dict[str, Any]:
    response = client.post(
        f"/api/graph/jobs/{job_id}/save-template", json={"name": "Reusable"}
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_template_created_job_starts_without_approval(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    source = _create(client)
    template = _save_template(client, source["id"])

    created = client.post(
        "/api/graph/jobs",
        json={
            "title": "From template",
            "graph": template["graph"],
            "workflow_id": template["id"],
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["plan_approval"] == "exempt"

    started = client.post(f"/api/graph/jobs/{created.json()['id']}/start")
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "running"


def test_scheduler_spawned_job_is_exempt(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    db = app.state.worker_db
    owner = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()["id"]
    graph = normalize_graph(
        {"nodes": [{"id": "only", "name": "Only", "instruction": "Do it"}]}
    )
    workflow_id = db.execute(
        "INSERT INTO workflows(name, description, category, status, steps, graph, inputs, created_by) "
        "VALUES ('Sched', '', 'other', 'active', '[]', ?, '[]', ?)",
        (json.dumps(graph), owner),
    ).lastrowid
    schedule_id = db.execute(
        "INSERT INTO schedules(workflow_id, cron, input, enabled, overlap_policy, created_by) "
        "VALUES (?, '* * * * *', '{}', 1, 'skip', ?)",
        (workflow_id, owner),
    ).lastrowid
    sched = dict(
        db.execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
    )

    job_id = _spawn_scheduled_job(app, sched, "2026-08-18T10:00")

    assert job_id is not None
    job = dict(db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())
    assert job["status"] == "running"
    assert json.loads(job["input"] or "{}")["plan_approval"] == "exempt"
    payload = client.get(f"/api/graph/jobs/{job_id}").json()
    assert payload["plan_approval"] == "exempt"


def test_spec_markdown_survives_create_into_payload(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    spec = "# Launch spec\n\n## Tickets\n\n- A: produce A"
    job = _create(client, spec_markdown=spec)

    assert job["spec_markdown"] == spec
    assert job["plan_approval"] == "required"
    assert job["plan_approved_at"] is None

    fetched = client.get(f"/api/graph/jobs/{job['id']}").json()
    assert fetched["spec_markdown"] == spec
    listed = client.get("/api/graph/jobs").json()["items"]
    assert listed[0]["spec_markdown"] == spec


def test_fresh_draft_input_carries_the_required_flag(tmp_path):
    app = _app(tmp_path)
    client = _client(app)
    job = _create(client)
    assert job["input"]["plan_approval"] == "required"
    # The caller's own input values are untouched.
    assert job["input"]["brief"] == "launch"


def test_node_prompt_quotes_spec_and_acceptance_when_present():
    node = {
        "id": "a",
        "name": "A",
        "instruction": "produce A",
        "output_kind": "text",
        "acceptance": "A is written to the report. The report names its sources.",
    }
    prompt = build_node_prompt(
        node, {"job_input": {}, "upstream": []}, spec_markdown="# Spec\n\nGoal: ship."
    )
    assert "<plan_spec>" in prompt
    assert "# Spec\n\nGoal: ship." in prompt
    assert "ACCEPTANCE CRITERIA" in prompt
    assert "A is written to the report." in prompt

    without = build_node_prompt(node, {"job_input": {}, "upstream": []})
    assert "<plan_spec>" not in without


def test_node_prompt_is_unchanged_without_spec_and_acceptance():
    node = {"id": "a", "name": "A", "instruction": "produce A", "output_kind": "text"}
    inputs = {"job_input": {"brief": "x"}, "upstream": []}
    assert build_node_prompt(node, inputs) == build_node_prompt(
        node, inputs, spec_markdown=None
    )
    assert "<plan_spec>" not in build_node_prompt(node, inputs)
    assert "ACCEPTANCE CRITERIA" not in build_node_prompt(node, inputs)


def test_node_prompt_truncates_a_long_spec():
    node = {"id": "a", "name": "A", "instruction": "produce A", "output_kind": "text"}
    prompt = build_node_prompt(
        node, {"job_input": {}, "upstream": []}, spec_markdown="x" * 9000
    )
    assert "spec truncated" in prompt
    assert "x" * 9000 not in prompt


def test_blueprint_parse_round_trips_spec_markdown():
    raw = (
        '{"name":"Launch","description":"d","category":"research",'
        '"spec_markdown":"# Spec\\n\\nGoal: launch.",'
        '"graph":{"nodes":['
        '{"id":"collect","name":"Collect","instruction":"Collect facts",'
        '"acceptance":"Facts are listed.","spec_ref":"# Collect"}],'
        '"edges":[]}}'
    )

    draft = wf.parse_blueprint(raw)

    assert draft["spec_markdown"] == "# Spec\n\nGoal: launch."
    assert draft["graph"]["nodes"][0]["acceptance"] == "Facts are listed."
    assert draft["graph"]["nodes"][0]["spec_ref"] == "# Collect"


def test_blueprint_parse_without_spec_omits_the_key():
    raw = (
        '{"name":"Launch","graph":{"nodes":['
        '{"id":"collect","name":"Collect","instruction":"Collect facts"}],"edges":[]}}'
    )
    draft = wf.parse_blueprint(raw)
    assert "spec_markdown" not in draft


def test_normalize_graph_passes_ticket_metadata_through():
    graph = normalize_graph(
        {
            "nodes": [
                {
                    "id": "a",
                    "name": "A",
                    "instruction": "produce A",
                    "acceptance": "A exists.",
                    "spec_ref": "# A",
                }
            ]
        }
    )
    assert graph["nodes"][0]["acceptance"] == "A exists."
    assert graph["nodes"][0]["spec_ref"] == "# A"
