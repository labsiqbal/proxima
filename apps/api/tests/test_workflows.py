from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

from proxima_api import db
from proxima_api import workflows as wf
from proxima_api.graph import GraphValidationError
from proxima_api.main import create_app


def _client(tmp_path):
    app = create_app(
        {
            "database_path": str(tmp_path / "proxima.db"),
            "workspace_root": str(tmp_path / "ws"),
            "projectctl_path": "/usr/bin/true",
            "seed_users": [{"username": "bob", "os_user": "bob"}],
            "start_worker": False,
        }
    )
    c = TestClient(app)
    tok = c.post("/auth/auto").json()["token"]
    c.headers.update({"Authorization": f"Bearer {tok}"})
    return c


def test_schema_has_workflows_and_jobs_tables(tmp_path):
    conn = sqlite3.connect(tmp_path / "proxima.db")
    db.init_db(conn)
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"workflows", "jobs"} <= names
    jcols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)")}
    assert {
        "workflow_id",
        "session_id",
        "status",
        "current_step_idx",
        "input",
        "steps_state",
        "schedule_id",
        "archived_at",
    } <= jcols
    scols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert "job_id" in scols
    assert "manual_title" in scols


# --- workflows.py helpers ---


def test_normalize_step_fills_defaults():
    s = wf.normalize_step({"name": "Keyword Research", "instruction": "find keywords"})
    assert s["id"]
    assert s["expected_output"] == ""
    assert s["type"] == "other"
    assert s["review_required"] is False


def test_build_step_prompt_includes_instruction_and_contract():
    s = wf.normalize_step(
        {"name": "Draft", "instruction": "write the article", "expected_output": "markdown article"}
    )
    p = wf.build_step_prompt(s, idx=2, total=5)
    assert "write the article" in p
    assert "markdown article" in p
    assert "step 3 of 5" in p.lower()
    assert "BLOCKED" in p


def test_step_state_from_snapshots_with_exec_fields():
    s = wf.normalize_step({"name": "A", "instruction": "do a"})
    st = wf.step_state_from(s)
    assert st["status"] == "queued"
    assert st["run_id"] is None
    assert st["output_summary"] is None
    assert st["name"] == "A"


# --- linear → graph conversion ---


def test_linear_steps_to_graph_preserves_fields_and_chains_edges():
    steps = wf.normalize_steps(
        [
            {
                "name": "Research",
                "instruction": "find {{topic}}",
                "expected_output": "notes",
                "rules": "cite sources",
                "skill_ids": ["firecrawl"],
                "review_required": True,
            },
            {"name": "Draft", "instruction": "write it"},
        ]
    )
    inputs = [{"id": "topic", "label": "Topic", "kind": "text", "required": True}]

    graph = wf.linear_steps_to_graph(steps, inputs)

    trigger, first, second = graph["nodes"]
    assert trigger["type"] == "trigger"
    assert trigger["trigger_kind"] == "manual"
    assert trigger["output_kind"] == "json"
    assert trigger["inputs"][0]["id"] == "topic"
    assert first["id"] == steps[0]["id"]
    assert first["type"] == "agent"
    assert first["name"] == "Research"
    assert first["instruction"] == "find {{topic}}"
    assert first["expected_output"] == "notes"
    assert first["rules"] == "cite sources"
    assert first["skill_ids"] == ["firecrawl"]
    assert first["review_required"] is True
    assert first["output_kind"] == "text"
    assert second["id"] == steps[1]["id"]
    assert graph["edges"] == [
        {"from": trigger["id"], "to": steps[0]["id"]},
        {"from": steps[0]["id"], "to": steps[1]["id"]},
    ]


def test_linear_steps_to_graph_drops_the_step_classification():
    steps = wf.normalize_steps(
        [{"name": "A", "instruction": "a", "type": "research"}]
    )
    graph = wf.linear_steps_to_graph(steps)
    agent = graph["nodes"][1]
    assert agent["type"] == "agent"
    assert "research" not in agent.values()


def test_linear_steps_to_graph_materializes_depends_on_as_edges():
    steps = wf.normalize_steps(
        [
            {"id": "fetch", "name": "A", "instruction": "a"},
            {"id": "mid", "name": "B", "instruction": "b"},
            {"id": "last", "name": "C", "instruction": "c", "depends_on": ["fetch"]},
        ]
    )
    graph = wf.linear_steps_to_graph(steps)
    assert {"from": "fetch", "to": "last"} in graph["edges"]
    assert {"from": "mid", "to": "last"} in graph["edges"]  # chain edge kept
    assert all("depends_on" not in node for node in graph["nodes"])


def test_linear_steps_to_graph_renames_trigger_on_id_collision():
    steps = wf.normalize_steps([{"id": "trigger", "name": "A", "instruction": "a"}])
    graph = wf.linear_steps_to_graph(steps)
    assert graph["nodes"][0]["id"] == "trigger-2"
    assert graph["edges"] == [{"from": "trigger-2", "to": "trigger"}]


def test_linear_steps_to_graph_validates_through_normalize_graph():
    steps = wf.normalize_steps([{"name": "A", "instruction": "a"}])
    with pytest.raises(GraphValidationError):
        wf.linear_steps_to_graph(steps, [{"id": "bad id!", "label": "X"}])


def test_workflow_crud(tmp_path):
    # POST /api/workflows converts the step list to a graph template — a linear
    # template is never stored again. The graph template surfaces via
    # /api/graph/templates; the legacy linear list stays empty by design.
    c = _client(tmp_path)
    r = c.post(
        "/api/workflows",
        json={
            "name": "SEO Article",
            "steps": [
                {"name": "Keyword Research", "instruction": "find keywords"},
                {"name": "Draft", "instruction": "write it"},
            ],
        },
    )
    assert r.status_code == 200, r.text
    wid = r.json()["id"]
    assert r.json()["steps"] == []
    agents = [n for n in r.json()["graph"]["nodes"] if n.get("type") == "agent"]
    assert [n["name"] for n in agents] == ["Keyword Research", "Draft"]
    assert all(w["id"] != wid for w in c.get("/api/workflows").json())
    templates = c.get("/api/graph/templates").json()["items"]
    assert any(w["id"] == wid and w["name"] == "SEO Article" for w in templates)
    # Graph templates are authored on the canvas: only lifecycle moves here.
    assert c.patch(f"/api/workflows/{wid}", json={"name": "SEO Article v2"}).status_code == 422
    assert c.patch(f"/api/workflows/{wid}", json={"status": "archived"}).json()["status"] == "archived"
    # archived hidden from the default graph template list
    assert all(w["id"] != wid for w in c.get("/api/graph/templates").json()["items"])


def test_create_workflow_rejects_empty_steps(tmp_path):
    # A trigger-only graph is unrunnable; refuse it at the factory instead of
    # letting a scheduler spawn a plan that stalls.
    c = _client(tmp_path)
    r = c.post("/api/workflows", json={"name": "Empty", "steps": []})
    assert r.status_code == 422


def test_delete_workflow_removes_iterate_session(tmp_path):
    # The iterate route is retired, but legacy iterate sessions (a chat row
    # linked via sessions.workflow_id) still go with their workflow on delete.
    c = _client(tmp_path)
    wf_body = c.post(
        "/api/workflows",
        json={"name": "Recipe", "steps": [{"name": "A", "instruction": "do a"}]},
    ).json()
    db = c.app.state.db
    owner = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()["id"]
    sid = db.execute(
        "INSERT INTO sessions(title, owner_user_id, visibility, workflow_id) "
        "VALUES ('⚙ Recipe', ?, 'private', ?)",
        (owner, wf_body["id"]),
    ).lastrowid
    assert db.execute("SELECT workflow_id FROM sessions WHERE id = ?", (sid,)).fetchone()["workflow_id"] == wf_body["id"]

    r = c.delete(f"/api/workflows/{wf_body['id']}")

    assert r.status_code == 200
    assert c.app.state.db.execute("SELECT 1 FROM sessions WHERE id = ?", (sid,)).fetchone() is None
    assert all(s["id"] != sid for s in c.get("/api/sessions").json()["sessions"])


def test_workflow_list_filters_by_project_slug(tmp_path):
    # Templates created through this API are graph templates now: the legacy
    # linear list stays empty for both projects, and they surface through
    # /api/graph/templates with the same project filter.
    c = _client(tmp_path)
    assert c.post("/api/projects", json={"slug": "alpha", "name": "Alpha"}).status_code == 201
    assert c.post("/api/projects", json={"slug": "beta", "name": "Beta"}).status_code == 201
    wa = c.post(
        "/api/workflows",
        json={"project_slug": "alpha", "name": "Alpha Flow", "steps": [{"name": "A", "instruction": "do alpha"}]},
    ).json()
    wb = c.post(
        "/api/workflows",
        json={"project_slug": "beta", "name": "Beta Flow", "steps": [{"name": "B", "instruction": "do beta"}]},
    ).json()

    assert c.get("/api/workflows?project_slug=alpha").json() == []
    assert c.get("/api/workflows?project_slug=beta").json() == []

    alpha = c.get("/api/graph/templates?project_slug=alpha").json()["items"]
    beta = c.get("/api/graph/templates?project_slug=beta").json()["items"]

    assert [w["id"] for w in alpha] == [wa["id"]]
    assert [w["id"] for w in beta] == [wb["id"]]
