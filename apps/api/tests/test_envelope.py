"""Typed result envelopes for graph nodes (envelope.py).

Covers the pure parser/wrappers plus the graph advancer's acceptance
behavior: per-outcome disposal, the implicit-text compatibility wrap, the
deterministic missing_envelope failure on typed contracts, the legacy
DECISION_NEEDED fallback, and the structured upstream hand-off.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi.testclient import TestClient

from proxima_api.envelope import (
    Envelope,
    implicit_text_envelope,
    missing_envelope_failure,
    parse_envelope,
    render_envelope,
)
from proxima_api.graph import normalize_graph
from proxima_api.main import create_app


# ── pure parser / wrappers ────────────────────────────────────────────────


def test_parse_envelope_reads_the_last_fenced_block():
    reply = (
        "Here is the prose the owner reads.\n"
        "```proxima-envelope\n"
        '{"outcome": "failed", "summary": "stale first block"}\n'
        "```\n"
        "more prose\n"
        "```proxima-envelope\n"
        '{"outcome": "succeeded", "summary": "did it", "outputs": {"title": "T"}, '
        '"files_modified": ["a.md"]}\n'
        "```\n"
    )

    envelope = parse_envelope(reply)

    assert envelope is not None
    assert envelope.outcome == "succeeded"
    assert envelope.summary == "did it"
    assert envelope.outputs == {"title": "T"}
    assert envelope.files_modified == ["a.md"]


def test_parse_envelope_rejects_malformed_blocks():
    assert parse_envelope("plain prose, no block at all") is None
    assert parse_envelope("```proxima-envelope\nnot json\n```") is None
    assert parse_envelope('```proxima-envelope\n["not", "a dict"]\n```') is None
    assert parse_envelope('```proxima-envelope\n{"outcome": "maybe"}\n```') is None
    assert parse_envelope('```proxima-envelope\n{"outcome": "succeeded", "summary": 3}\n```') is None
    # An ordinary json fence is not an envelope.
    assert parse_envelope('```json\n{"outcome": "succeeded"}\n```') is None


def test_implicit_and_missing_wrappers():
    implicit = implicit_text_envelope("  the whole reply  ")
    assert implicit.outcome == "succeeded"
    assert implicit.outputs == "the whole reply"
    assert implicit.summary == "the whole reply"

    missing = missing_envelope_failure()
    assert missing.outcome == "failed"
    assert missing.summary.startswith("missing_envelope:")


def test_render_envelope_roundtrips_through_the_parser():
    rendered = render_envelope(
        Envelope(outcome="failed", summary="no output (stop reason: end_turn)")
    )
    parsed = parse_envelope(f"prose first\n\n{rendered}")
    assert parsed is not None
    assert parsed.outcome == "failed"
    assert parsed.summary == "no output (stop reason: end_turn)"


# ── advancer acceptance ───────────────────────────────────────────────────


def _app(tmp_path):
    config: dict[str, Any] = {
        "database_path": str(tmp_path / "proxima.db"),
        "workspace_root": str(tmp_path / "ws"),
        "projectctl_path": "/usr/bin/true",
        "seed_users": [
            {"username": "bob", "os_user": "bob"}
        ],
        "start_worker": False,
    }
    return create_app(config)


def _client(app) -> TestClient:
    client = TestClient(app)
    token = client.post("/auth/auto").json()["token"]
    client.headers.update({"Authorization": f"Bearer {token}"})
    return client


def _create_graph_job(app, graph: dict[str, Any]) -> int:
    db = app.state.worker_db
    owner = db.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()["id"]
    profile = db.execute(
        "SELECT * FROM profiles WHERE user_id = ? ORDER BY is_default DESC, id LIMIT 1",
        (owner,),
    ).fetchone()
    session_id = db.execute(
        """
        INSERT INTO sessions(
          title, owner_user_id, profile_id, runner_id, visibility, mode
        ) VALUES ('Graph parent', ?, ?, ?, 'private', 'chat')
        """,
        (owner, profile["id"], profile["runner_id"]),
    ).lastrowid
    job_id = db.execute(
        """
        INSERT INTO jobs(
          session_id, title, status, input, steps_state, engine, graph, created_by
        ) VALUES (?, 'Graph job', 'running', ?, '[]', 'graph', ?, ?)
        """,
        (
            session_id,
            json.dumps({"brief": "Launch plan"}),
            json.dumps(graph),
            owner,
        ),
    ).lastrowid
    db.execute("UPDATE sessions SET job_id = ? WHERE id = ?", (job_id, session_id))
    if job_id is None:
        raise AssertionError("graph job insert did not return an id")
    return job_id


def _single_node_graph(**node_fields: Any) -> dict[str, Any]:
    node = {"id": "only", "name": "Only", "instruction": "Produce output"}
    node.update(node_fields)
    return normalize_graph({"nodes": [node]})


def _state(app, job_id: int, node_id: str) -> dict[str, Any]:
    row = app.state.worker_db.execute(
        "SELECT * FROM node_states WHERE job_id = ? AND node_id = ?",
        (job_id, node_id),
    ).fetchone()
    return dict(row)


def _finish_run_row(app, run_id: int) -> dict[str, Any]:
    app.state.worker_db.execute(
        "UPDATE runs SET status='completed', finished_at=CURRENT_TIMESTAMP WHERE id=?",
        (run_id,),
    )
    return dict(
        app.state.worker_db.execute(
            "SELECT * FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
    )


def _reply(envelope: Envelope, prose: str = "human-facing prose") -> str:
    return f"{prose}\n\n{render_envelope(envelope)}"


def _advance_only_node(app, job_id: int, answer: str) -> dict[str, Any]:
    run_id = app.state.worker.graph_executor.dispatch_ready(job_id)[0]
    run = _finish_run_row(app, run_id)
    app.state.worker._advance_job(run, answer)
    return _state(app, job_id, "only")


def test_succeeded_envelope_persists_output_and_envelope(tmp_path):
    app = _app(tmp_path)
    _client(app)
    job_id = _create_graph_job(app, _single_node_graph(output_kind="text"))

    node = _advance_only_node(
        app,
        job_id,
        _reply(
            Envelope(
                outcome="succeeded",
                summary="Drafted the brief",
                outputs="the full brief text",
                files_modified=["docs/brief.md"],
            )
        ),
    )

    assert node["status"] == "done"
    assert json.loads(node["output"]) == "the full brief text"
    persisted = json.loads(node["envelope"])
    assert persisted["outcome"] == "succeeded"
    assert persisted["summary"] == "Drafted the brief"
    assert persisted["files_modified"] == ["docs/brief.md"]


def test_failed_envelope_fails_the_node_without_a_contract_failure(tmp_path):
    app = _app(tmp_path)
    _client(app)
    job_id = _create_graph_job(app, _single_node_graph())

    node = _advance_only_node(
        app,
        job_id,
        _reply(Envelope(outcome="failed", summary="could not reach the API")),
    )

    assert node["status"] == "failed"
    assert node["error"] == "could not reach the API"
    # An honest agent-reported failure is not the agent being confused about
    # the contract: the satpam counter stays untouched.
    assert node["contract_failures"] == 0
    assert json.loads(node["envelope"])["outcome"] == "failed"
    job_status = app.state.worker_db.execute(
        "SELECT status FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()["status"]
    assert job_status == "review"


def test_blocked_envelope_fails_the_node_with_the_agents_reason(tmp_path):
    app = _app(tmp_path)
    _client(app)
    job_id = _create_graph_job(app, _single_node_graph())

    node = _advance_only_node(
        app,
        job_id,
        _reply(Envelope(outcome="blocked", summary="missing read access to the repo")),
    )

    assert node["status"] == "failed"
    assert "missing read access" in node["error"]
    assert node["contract_failures"] == 0


def test_decision_needed_envelope_parks_the_node_with_its_question(tmp_path):
    app = _app(tmp_path)
    _client(app)
    job_id = _create_graph_job(app, _single_node_graph())

    node = _advance_only_node(
        app,
        job_id,
        _reply(
            Envelope(
                outcome="decision_needed",
                summary="a real fork only the owner can call",
                question="Ship as a CLI or a web app?",
            )
        ),
    )

    assert node["status"] == "review"
    assert node["question"] == "Ship as a CLI or a web app?"
    assert node["answer"] is None
    assert json.loads(node["envelope"])["outcome"] == "decision_needed"
    job_status = app.state.worker_db.execute(
        "SELECT status FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()["status"]
    assert job_status == "review"


def test_legacy_decision_prefix_still_parks_as_a_narrow_fallback(tmp_path):
    app = _app(tmp_path)
    _client(app)
    job_id = _create_graph_job(app, _single_node_graph())

    node = _advance_only_node(app, job_id, "DECISION_NEEDED: CLI or web app?")

    assert node["status"] == "review"
    assert node["question"] == "CLI or web app?"


def test_missing_envelope_on_a_text_contract_wraps_implicitly(tmp_path):
    app = _app(tmp_path)
    _client(app)
    job_id = _create_graph_job(app, _single_node_graph(output_kind="text"))

    node = _advance_only_node(app, job_id, "verified facts, no envelope at all")

    assert node["status"] == "done"
    assert json.loads(node["output"]) == "verified facts, no envelope at all"
    persisted = json.loads(node["envelope"])
    assert persisted["outcome"] == "succeeded"
    assert persisted["outputs"] == "verified facts, no envelope at all"


def test_missing_envelope_on_a_typed_contract_fails_deterministically(tmp_path):
    app = _app(tmp_path)
    _client(app)
    job_id = _create_graph_job(app, _single_node_graph(output_kind="json"))

    node = _advance_only_node(app, job_id, '{"title": "raw json, no envelope"}')

    assert node["status"] == "failed"
    assert "missing_envelope" in node["error"]
    assert node["contract_failures"] == 1
    job_status = app.state.worker_db.execute(
        "SELECT status FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()["status"]
    assert job_status == "review"


def test_invalid_envelope_outputs_count_as_a_contract_failure(tmp_path):
    app = _app(tmp_path)
    _client(app)
    graph = _single_node_graph(
        output_kind="json",
        output_schema={
            "type": "object",
            "required": ["title"],
            "properties": {"title": {"type": "string"}},
        },
    )
    job_id = _create_graph_job(app, graph)

    node = _advance_only_node(
        app,
        job_id,
        _reply(Envelope(outcome="succeeded", summary="done", outputs={"nope": 1})),
    )

    assert node["status"] == "failed"
    assert "does not match schema" in node["error"]
    assert node["contract_failures"] == 1


def test_node_prompt_teaches_the_envelope_not_the_sentinels(tmp_path):
    app = _app(tmp_path)
    _client(app)
    job_id = _create_graph_job(app, _single_node_graph())

    run_id = app.state.worker.graph_executor.dispatch_ready(job_id)[0]

    prompt = app.state.worker_db.execute(
        "SELECT prompt FROM runs WHERE id = ?", (run_id,)
    ).fetchone()["prompt"]
    assert "```proxima-envelope" in prompt
    assert '"outcome"' in prompt
    assert "decision_needed" in prompt
    # The sentinel contracts are gone from what we teach (the DECISION_NEEDED
    # prefix stays recognized as an untaught in-flight fallback).
    assert "BLOCKED:" not in prompt
    assert "DECISION_NEEDED:" not in prompt


def test_upstream_handoff_carries_summary_outputs_and_files(tmp_path):
    app = _app(tmp_path)
    _client(app)
    graph = normalize_graph(
        {
            "nodes": [
                {"id": "collect", "name": "Collect", "instruction": "Collect facts"},
                {"id": "deliver", "name": "Deliver", "depends_on": ["collect"]},
            ]
        }
    )
    job_id = _create_graph_job(app, graph)
    collect_run = _finish_run_row(
        app, app.state.worker.graph_executor.dispatch_ready(job_id)[0]
    )

    app.state.worker._advance_job(
        collect_run,
        _reply(
            Envelope(
                outcome="succeeded",
                summary="Collected the facts",
                outputs="verified facts",
                files_modified=["notes.md"],
            )
        ),
    )

    deliver = _state(app, job_id, "deliver")
    assert deliver["status"] == "running"
    inputs = json.loads(deliver["inputs"])
    entry = inputs["upstream"][0]
    assert entry["node_id"] == "collect"
    assert entry["summary"] == "Collected the facts"
    assert entry["outputs"] == "verified facts"
    assert entry["files_modified"] == ["notes.md"]


def test_upstream_falls_back_to_plain_output_without_an_envelope(tmp_path):
    app = _app(tmp_path)
    _client(app)
    graph = normalize_graph(
        {
            "nodes": [
                {"id": "start", "type": "trigger", "name": "When I run it"},
                {"id": "work", "name": "Work", "depends_on": ["start"]},
            ]
        }
    )
    job_id = _create_graph_job(app, graph)

    run_ids = app.state.worker.graph_executor.dispatch_ready(job_id)

    assert len(run_ids) == 1  # only the work node runs; the trigger resolves
    work = _state(app, job_id, "work")
    entry = json.loads(work["inputs"])["upstream"][0]
    # Triggers predate envelopes: the legacy output shape still reads fine.
    assert entry["output"] == {"brief": "Launch plan"}
    assert "summary" not in entry
