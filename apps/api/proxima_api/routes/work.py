"""Workflow / job / schedule routes for the Proxima API.

Extracted from main.py via the register() pattern: handler bodies move VERBATIM;
register() rebinds the shared create_app closures from `deps` as locals. These
three domains share helpers (_workflow_or_404, resolve_project_id) so they live
together. No behavior change.
"""
from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from fastapi import Depends, Header, HTTPException

from ..auth import iso_now
from .. import artifact_registry
from .. import master_decisions
from .. import repo_remote
from .. import schedule_policy
from .. import satpam
from .. import scheduler
from .. import state
from .. import workflows as wf
from .. import worktrees
from ..graph import normalize_graph
from ..task_delegation import (
    TaskDelegationError,
    TaskDelegationRequest,
    new_idempotency_key,
)
from ..master_persistence import canonical_job_payload
from ..run_projection import effective_job_status_sql
from ..task_state_events import append_task_update
from ..schemas import (
    JobApproveRequest, JobCreateRequest, JobRejectRequest, JobRunLinkRequest,
    ScheduleCreateRequest, ScheduleUpdateRequest, WorkflowCreateRequest,
    WorkflowUpdateRequest,
)


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"expected integer-compatible value, got {value!r}") from exc


def _decode_json(value: Any) -> Any:
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("expected valid JSON") from exc


def register(app, deps):
    db = deps["db"]
    current_user = deps["current_user"]
    profile_for_user = deps["profile_for_user"]
    resolve_project_id = deps["resolve_project_id"]

    def _process_task_projection(task_event: dict[str, int]) -> None:
        outbox_id = task_event.get("projection_outbox_id")
        projection = getattr(app.state, "master_projection", None)
        if outbox_id is not None and projection is not None:
            projection.safe_process_task_outbox(outbox_id)

    def _workflow_payload(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["steps"] = _decode_json(d.get("steps") or "[]")
        d["inputs"] = _decode_json(d.get("inputs") or "[]")
        if d.get("graph"):
            d["graph"] = _decode_json(d["graph"])
        return d

    def _workflow_or_404(workflow_id: int, user: dict[str, Any]) -> sqlite3.Row:
        """A LINEAR workflow, for the legacy linear editor routes. Rejecting
        graph-backed rows here is what stops a graph template being edited as
        if it were an ordered recipe."""
        row = db().execute("SELECT * FROM workflows WHERE id = ?", (workflow_id,)).fetchone()
        if not row or row["graph"] is not None:
            raise HTTPException(status_code=404, detail="workflow not found")
        return row

    def _any_workflow_or_404(workflow_id: int, user: dict[str, Any]) -> sqlite3.Row:
        """Either engine — for operations that treat the workflows row as a whole
        (scheduling it, deleting it), where linear-vs-graph makes no difference."""
        row = db().execute("SELECT * FROM workflows WHERE id = ?", (workflow_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="workflow not found")
        return row

    @app.post("/api/workflows")
    def create_workflow(payload: WorkflowCreateRequest, user: dict[str, Any] = Depends(current_user)):
        # Graph convergence (ADR-0001): the linear engine is retired as a
        # factory, so an incoming step list is converted to its graph
        # equivalent and stored as a graph template — a linear template is
        # never written again. `graph IS NOT NULL` is the discriminator every
        # reader (list, scheduler, delegation) keys on.
        steps = wf.normalize_steps(payload.steps)
        if not steps:
            # A trigger-only graph is unrunnable (nothing to dispatch); refuse
            # it here rather than letting a scheduler spawn a plan that stalls.
            raise HTTPException(status_code=422, detail="a workflow needs at least one step")
        graph = wf.linear_steps_to_graph(steps, payload.inputs or [])
        project_id = resolve_project_id(payload.project_id, payload.project_slug, user)
        cur = db().execute(
            "INSERT INTO workflows(project_id, name, description, category, steps, inputs, graph, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, payload.name, payload.description, payload.category, "[]", json.dumps(payload.inputs or []), json.dumps(graph, ensure_ascii=False), user["id"]),
        )
        return _workflow_payload(_any_workflow_or_404(_as_int(cur.lastrowid), user))

    @app.get("/api/workflows")
    def list_workflows(project_id: int | None = None, project_slug: str | None = None, user: dict[str, Any] = Depends(current_user)):
        # Single-user: scope to rows the owner created or that belong to a project they own.
        project_filter_id = resolve_project_id(project_id, project_slug, user) if (project_id is not None or project_slug) else None
        if project_filter_id is None:
            rows = db().execute(
                "SELECT * FROM workflows WHERE graph IS NULL AND status != 'archived' "
                "AND (created_by = ? OR project_id IN "
                "(SELECT id FROM projects WHERE owner_user_id = ?)) "
                "ORDER BY updated_at DESC, id DESC",
                (user["id"], user["id"]),
            ).fetchall()
        else:
            rows = db().execute(
                "SELECT * FROM workflows WHERE graph IS NULL AND status != 'archived' "
                "AND (created_by = ? OR project_id IN "
                "(SELECT id FROM projects WHERE owner_user_id = ?)) "
                "AND project_id = ? ORDER BY updated_at DESC, id DESC",
                (user["id"], user["id"], project_filter_id),
            ).fetchall()
        return [_workflow_payload(r) for r in rows]

    @app.get("/api/workflows/{workflow_id}")
    def get_workflow(workflow_id: int, user: dict[str, Any] = Depends(current_user)):
        return _workflow_payload(_workflow_or_404(workflow_id, user))

    @app.patch("/api/workflows/{workflow_id}")
    def update_workflow(workflow_id: int, payload: WorkflowUpdateRequest, user: dict[str, Any] = Depends(current_user)):
        row = _any_workflow_or_404(workflow_id, user)
        if row["graph"] is not None:
            # Lifecycle only for graph templates: pause (draft) ⇄ resume (active) ⇄
            # archive. The scheduler fires none but 'active', so pausing a template is
            # how its schedules stop while it is being revised.
            if any(value is not None for value in (
                payload.name, payload.description, payload.category, payload.steps, payload.inputs
            )):
                raise HTTPException(status_code=422, detail="graph templates are authored on the canvas; only status can be changed here")
            if payload.status is not None:
                current, target = row["status"], payload.status
                if target == "archived" and current != "archived":
                    # Remember the pre-archive status so restore can bring the
                    # template back exactly as it left (a paused template stays
                    # paused, its schedules stay stopped).
                    db().execute(
                        "UPDATE workflows SET status='archived', pre_archive_status=?, "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (current, workflow_id),
                    )
                elif current == "archived" and target != "archived":
                    # Restore: reinstate the saved pre-archive status and consume
                    # it. Legacy rows archived before this column existed have no
                    # saved value, so they fall back to the requested target.
                    restored = row["pre_archive_status"] or target
                    db().execute(
                        "UPDATE workflows SET status=?, pre_archive_status=NULL, "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (restored, workflow_id),
                    )
                else:
                    db().execute(
                        "UPDATE workflows SET status=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (target, workflow_id),
                    )
            return _workflow_payload(_any_workflow_or_404(workflow_id, user))
        steps = json.dumps(wf.normalize_steps(payload.steps)) if payload.steps is not None else None
        inputs = json.dumps(payload.inputs) if payload.inputs is not None else None
        if any(value is not None for value in (
            payload.name, payload.description, payload.category, payload.status, steps, inputs
        )):
            db().execute(
                "UPDATE workflows SET name=COALESCE(?,name), "
                "description=COALESCE(?,description), category=COALESCE(?,category), "
                "status=COALESCE(?,status), steps=COALESCE(?,steps), "
                "inputs=COALESCE(?,inputs), updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (
                    payload.name, payload.description, payload.category, payload.status,
                    steps, inputs, workflow_id,
                ),
            )
        return _workflow_payload(_workflow_or_404(workflow_id, user))

    @app.delete("/api/workflows/{workflow_id}")
    def delete_workflow(workflow_id: int, user: dict[str, Any] = Depends(current_user)):
        # Either engine: deleting a graph template is the same row-level operation as
        # deleting a linear recipe — schedules go with it, past jobs keep their frozen
        # snapshot.
        _any_workflow_or_404(workflow_id, user)
        # Permanent delete. FKs cascade: schedules are removed (ON DELETE CASCADE) and
        # past jobs keep their frozen step snapshot (jobs.workflow_id -> NULL).
        db().execute("DELETE FROM schedules WHERE workflow_id = ?", (workflow_id,))
        db().execute("DELETE FROM sessions WHERE workflow_id = ?", (workflow_id,))
        db().execute("UPDATE jobs SET workflow_id = NULL WHERE workflow_id = ?", (workflow_id,))
        db().execute("DELETE FROM workflows WHERE id = ?", (workflow_id,))
        return {"ok": True, "id": workflow_id}

    # --- Jobs (executions: a workflow run, or an ad-hoc 1-step task) ---

    def _job_payload(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        d["input"] = _decode_json(d["input"]) if d.get("input") else None
        d["steps_state"] = _decode_json(d.get("steps_state") or "[]")
        if d.get("project_id") and (
            not d.get("project_slug") or not d.get("project_name")
        ):
            pr = db().execute(
                "SELECT slug, name FROM projects WHERE id = ?", (d["project_id"],)
            ).fetchone()
            d["project_slug"] = pr["slug"] if pr else None
            d["project_name"] = pr["name"] if pr else None
        # Repo jobs (slice 2): surface the worktree lifecycle for the review UI.
        # Only when a row exists - flag-off installs have none, so their job
        # payloads are unchanged.
        wt = worktrees.job_worktree_row(db(), d["id"])
        if wt:
            d["worktree"] = worktrees.worktree_payload(wt)
        # Satpam interventions (slice 12): the job's supervision timeline, incl.
        # any pending restart approval card. Only attached when non-empty so
        # untouched jobs keep their exact pre-slice payload.
        satpam_rows = satpam.interventions_payload(db(), d["id"])
        if satpam_rows:
            d["satpam"] = satpam_rows
        delegation = db().execute(
            "SELECT * FROM task_delegations WHERE job_id = ?", (d["id"],)
        ).fetchone()
        if delegation:
            d["delegation"] = dict(delegation)
        dependencies = db().execute(
            "SELECT task_id, depends_on_task_id, required_status, created_at, updated_at "
            "FROM task_dependencies WHERE task_id = ? ORDER BY depends_on_task_id",
            (d["id"],),
        ).fetchall()
        if dependencies:
            d["dependencies"] = [dict(row) for row in dependencies]
        decision = db().execute(
            "SELECT * FROM master_decisions WHERE requesting_job_id = ? "
            "AND state IN ('pending', 'deferred') ORDER BY id DESC LIMIT 1",
            (d["id"],),
        ).fetchone()
        if decision:
            d["master_decision"] = master_decisions.decision_payload(
                db(), decision
            )
        return canonical_job_payload(d, connection=db())

    def _job_or_404(job_id: int, user: dict[str, Any]) -> sqlite3.Row:
        row = db().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="job not found")
        return row

    def _rollback(conn: sqlite3.Connection) -> None:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError as _exc:
            pass

    @app.post("/api/jobs")
    def create_job(
        payload: JobCreateRequest,
        user: dict[str, Any] = Depends(current_user),
        idempotency_key: str | None = Header(
            default=None, alias="Idempotency-Key"
        ),
    ):
        profile = profile_for_user(payload.profile_id, user)
        req_project_id = resolve_project_id(payload.project_id, payload.project_slug, user)
        if payload.workflow_id:
            # Either engine: every template created since the graph conversion
            # carries a graph; a legacy linear row predating migration 66 is
            # converted on the fly (same treatment as the delegation service).
            wfrow = _any_workflow_or_404(payload.workflow_id, user)
            title = payload.title or wfrow["name"]
            project_id = req_project_id if req_project_id is not None else wfrow["project_id"]
            brief = (
                (payload.input or {}).get("brief")
                or wfrow["description"]
                or wfrow["name"]
            )
            if wfrow["graph"] is not None:
                legacy_graph = normalize_graph(wfrow["graph"])
            else:
                legacy_graph = wf.linear_steps_to_graph(
                    _decode_json(wfrow["steps"] or "[]"),
                    _decode_json(wfrow["inputs"] or "[]"),
                )
        else:
            brief = (payload.input or {}).get("brief") or "Task"
            # An ad-hoc brief is a one-step recipe: it freezes as the equivalent
            # single-agent-node graph, never as a linear job.
            legacy_graph = wf.linear_steps_to_graph(
                [{"name": "Task", "instruction": brief}]
            )
            title = payload.title or brief[:80]
            project_id = req_project_id
        if project_id is None:
            if payload.target_area_id is not None:
                raise HTTPException(
                    status_code=422,
                    detail="target area not found in this job's project",
                )
            # Historical API clients may still create project-less scratch jobs.
            # They cannot carry a delegation audit because no exact Area exists.
            legacy = app.state.task_delegation.create_legacy_unscoped(
                user,
                title=title,
                brief=str(brief),
                profile=profile,
                input_data=payload.input or {},
                recipe_id=payload.workflow_id,
                graph=legacy_graph,
                connection=db(),
            )
            return _job_payload(_job_or_404(_as_int(legacy["id"]), user))

        if payload.target_area_id is None:
            area = db().execute(
                "SELECT * FROM project_areas WHERE project_id = ? AND kind = 'ops' "
                "AND source != 'excluded'",
                (project_id,),
            ).fetchone()
            routing_reason = "Compatibility defaulted to the Container Ops Area"
        else:
            area = db().execute(
                "SELECT * FROM project_areas WHERE id = ?",
                (payload.target_area_id,),
            ).fetchone()
            routing_reason = "Owner selected the Task Area"
        if (
            not area
            or area["source"] == "excluded"
            or area["project_id"] != project_id
        ):
            raise HTTPException(
                status_code=422,
                detail="target area not found in this job's project",
            )
        try:
            delegated = app.state.task_delegation.create_and_start(
                user,
                TaskDelegationRequest(
                    title=str(title),
                    brief=str(brief),
                    container_id=_as_int(project_id),
                    area_id=_as_int(area["id"]),
                    profile_id=_as_int(profile["id"]),
                    execution_policy=str(
                        (payload.input or {}).get("execution_policy") or "guarded"
                    ),
                    recipe_id=payload.workflow_id,
                    input_data=payload.input or {},
                    routing_mode="explicit",
                    routing_reason=routing_reason,
                    idempotency_key=idempotency_key
                    or new_idempotency_key("work"),
                ),
                start=False,
                connection=db(),
            )
        except TaskDelegationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        return _job_payload(_job_or_404(_as_int(delegated.job["id"]), user))

    @app.post("/api/jobs/{job_id}/start")
    def start_job(job_id: int, user: dict[str, Any] = Depends(current_user)):
        job = _job_or_404(job_id, user)
        if job["engine"] != "graph":
            # Linear drain shim: a linear job with no steps can never advance.
            # Graph jobs keep steps_state='[]' by design — their work lives in
            # node_states — so the check must not fire for them.
            steps = _decode_json(job["steps_state"] or "[]")
            if not steps:
                raise HTTPException(status_code=400, detail="job has no steps")
        if not job["session_id"]:
            raise HTTPException(status_code=409, detail="job session missing")
        try:
            app.state.task_delegation.start(
                job_id, user, connection=db()
            )
        except TaskDelegationError as exc:
            if exc.code == "worktree_failed":
                message = str(exc)
                prefix = "Cannot start repo Task: "
                if message.startswith(prefix):
                    message = message[len(prefix):]
                raise HTTPException(
                    status_code=409,
                    detail=f"cannot start repo job: {message}",
                ) from exc
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        return _job_payload(_job_or_404(job_id, user))

    @app.post("/api/jobs/{job_id}/link-run")
    def link_job_run(job_id: int, payload: JobRunLinkRequest, user: dict[str, Any] = Depends(current_user)):
        """Attach a project-scoped media run to a queued ad-hoc task.

        Chat and Ops share the proven /image and /design execution path, while the
        job remains the durable lifecycle owner (running -> review -> done).
        """
        job = _job_or_404(job_id, user)
        if job["workflow_id"] is not None or not job["project_id"] or not job["session_id"]:
            raise HTTPException(status_code=409, detail="only project-scoped ad-hoc tasks can link media runs")
        run = db().execute(
            "SELECT * FROM runs WHERE id=? AND session_id=? AND project_id=? AND user_id=?",
            (payload.run_id, job["session_id"], job["project_id"], user["id"]),
        ).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail="task media run not found")
        if run["kind"] not in {"media_image", "media_image-studio"}:
            raise HTTPException(status_code=422, detail="run is not an image or design task")
        if job["engine"] == "graph":
            # Media tasks are 1-agent-node graph jobs now: the media run takes
            # the place of the single node's runner attempt, and the result
            # retro-advances through the graph advancer like any node output.
            graph = normalize_graph(job["graph"] or "")
            agent_nodes = [n for n in graph.get("nodes", []) if n.get("type") == "agent"]
            if len(agent_nodes) != 1:
                raise HTTPException(status_code=409, detail="media task must have exactly one agent node")
            node_id = str(agent_nodes[0]["id"])
            node_state = db().execute(
                "SELECT * FROM node_states WHERE job_id=? AND node_id=?",
                (job_id, node_id),
            ).fetchone()
            if node_state is None:
                raise HTTPException(status_code=409, detail="media task node state missing")
            linked_id = node_state["run_id"]
            if linked_id is not None and _as_int(linked_id) != payload.run_id:
                raise HTTPException(status_code=409, detail="task already has a different run")
            if job["status"] == "queued":
                job_input = _decode_json(job["input"]) if job["input"] else {}
                with app.state.db_lock:
                    claimed = db().execute(
                        "UPDATE jobs SET status='running', started_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='queued'",
                        (job_id,),
                    )
                    if claimed.rowcount:
                        # The owner pressing link IS the manual trigger: resolve
                        # entry-point triggers without a runner (same shape as
                        # the graph executor's trigger resolution), then bind
                        # the single agent node to the media run as its attempt.
                        serialized_input = json.dumps(dict(job_input), ensure_ascii=False)
                        for trigger in (n for n in graph.get("nodes", []) if n.get("type") == "trigger"):
                            tstate = db().execute(
                                "SELECT * FROM node_states WHERE job_id=? AND node_id=?",
                                (job_id, str(trigger["id"])),
                            ).fetchone()
                            if not tstate or tstate["status"] != "pending":
                                continue
                            # Walk the ordinary lifecycle (pending -> ready ->
                            # running -> done) like the executor's trigger
                            # resolution; the state machine has no shortcuts.
                            claimed_trigger = state.guarded_node_transition(
                                db(), _as_int(tstate["id"]), "ready", ("pending",),
                                _as_int(tstate["version"]),
                            )
                            if not claimed_trigger:
                                continue
                            started = state.guarded_node_transition(
                                db(), _as_int(tstate["id"]), "running", ("ready",),
                                _as_int(tstate["version"]) + 1,
                                run_id=None,
                                inputs=json.dumps({"job_input": dict(job_input)}, ensure_ascii=False),
                                mark_started=True,
                            )
                            if started:
                                state.guarded_node_transition(
                                    db(), _as_int(tstate["id"]), "done", ("running",),
                                    _as_int(tstate["version"]) + 2,
                                    output_kind=str(trigger["output_kind"]),
                                    output=serialized_input, error=None, mark_finished=True,
                                )
                        state.guarded_node_transition(
                            db(), _as_int(node_state["id"]), "ready", ("pending",),
                            _as_int(node_state["version"]),
                        )
                        state.guarded_node_transition(
                            db(), _as_int(node_state["id"]), "running", ("ready",),
                            _as_int(node_state["version"]) + 1,
                            run_id=payload.run_id, mark_started=True,
                        )
                if claimed.rowcount == 0:
                    job = _job_or_404(job_id, user)
            elif job["status"] not in {"running", "review", "done"}:
                raise HTTPException(status_code=409, detail=f"task cannot link a run while {job['status']}")
            # Re-read after linking: a fast provider may have completed between the
            # initial authorization lookup and the queued -> running claim.
            run = db().execute("SELECT * FROM runs WHERE id=?", (payload.run_id,)).fetchone()
            if not run:
                raise HTTPException(status_code=404, detail="task media run disappeared")
            run_dict = dict(run)
            if run["status"] in {"completed", "failed", "cancelled"}:
                message = db().execute(
                    "SELECT content FROM messages WHERE run_id=? AND role='assistant' ORDER BY id DESC LIMIT 1",
                    (payload.run_id,),
                ).fetchone()
                answer = message["content"] if message else "Agent produced no output"
                if run["status"] == "completed":
                    app.state.worker.graph_advancers.advance_run(run_dict, answer, app.state.worker.add_event)
                else:
                    # A failed/cancelled media run fails the node attempt; the
                    # plan pauses in review exactly as if the runner had failed.
                    app.state.worker.graph_advancers.fail_run(run_dict, answer, app.state.worker.add_event)
            return _job_payload(_job_or_404(job_id, user))
        # Linear drain shim: legacy 1-step linear media tasks still in flight.
        steps = _decode_json(job["steps_state"] or "[]")
        if len(steps) != 1:
            raise HTTPException(status_code=409, detail="media task must have exactly one step")
        linked_id = steps[0].get("run_id")
        if linked_id is not None and _as_int(linked_id) != payload.run_id:
            raise HTTPException(status_code=409, detail="task already has a different run")
        if job["status"] == "queued":
            steps[0]["status"] = "running"
            steps[0]["run_id"] = payload.run_id
            steps[0]["started_at"] = run["started_at"] or iso_now()
            with app.state.db_lock:
                claimed = db().execute(
                    "UPDATE jobs SET status='running', started_at=CURRENT_TIMESTAMP, current_step_idx=0, steps_state=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='queued'",
                    (json.dumps(steps), job_id),
                )
            if claimed.rowcount == 0:
                job = _job_or_404(job_id, user)
        elif job["status"] not in {"running", "review", "done"}:
            raise HTTPException(status_code=409, detail=f"task cannot link a run while {job['status']}")
        # Re-read after linking: a fast provider may have completed between the
        # initial authorization lookup and the queued -> running claim.
        run = db().execute("SELECT * FROM runs WHERE id=?", (payload.run_id,)).fetchone()
        if not run:
            raise HTTPException(status_code=404, detail="task media run disappeared")
        run_dict = dict(run)
        if run["status"] in {"completed", "failed", "cancelled"}:
            message = db().execute(
                "SELECT content FROM messages WHERE run_id=? AND role='assistant' ORDER BY id DESC LIMIT 1",
                (payload.run_id,),
            ).fetchone()
            answer = message["content"] if message else "Agent produced no output"
            if run["status"] != "completed":
                answer = f"BLOCKED: {answer}"
            app.state.worker._advance_job(run_dict, answer)
        return _job_payload(_job_or_404(job_id, user))

    @app.get("/api/jobs")
    def list_jobs(
        status: str | None = None,
        workflow_id: int | None = None,
        project_id: int | None = None,
        project_slug: str | None = None,
        include_archived: bool = False,
        limit: int = 50,
        offset: int = 0,
        user: dict[str, Any] = Depends(current_user),
    ):
        # Drain window (ADR-0001): every NEW job is a graph job and surfaces via
        # /api/graph/jobs. This list intentionally serves linear history only —
        # in-flight linear jobs draining through the shim plus everything they
        # leave behind. Graph jobs are excluded BY DESIGN, not as a filter gap.
        # Nullable parameters keep this query static while retaining optional
        # filters.
        project_filter_id = resolve_project_id(project_id, project_slug, user) if (project_id is not None or project_slug) else None
        safe_limit = max(0, min(_as_int(limit), 200))
        safe_offset = max(0, _as_int(offset))
        status_filter = status or None
        status_expression = effective_job_status_sql("jobs")
        filters = (
            user["id"], user["id"], 1 if include_archived else 0,
            status_filter, status_filter, workflow_id, workflow_id,
            project_filter_id, project_filter_id,
        )
        total = db().execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE "
            "(created_by = ? OR project_id IN "
            "(SELECT id FROM projects WHERE owner_user_id = ?)) "
            "AND COALESCE(engine,'linear') = 'linear' "
            "AND (? = 1 OR archived_at IS NULL) "
            f"AND (? IS NULL OR {status_expression} = ?) "
            "AND (? IS NULL OR workflow_id = ?) "
            "AND (? IS NULL OR project_id = ?)",
            filters,
        ).fetchone()["c"]
        rows = db().execute(
            "SELECT * FROM jobs WHERE "
            "(created_by = ? OR project_id IN "
            "(SELECT id FROM projects WHERE owner_user_id = ?)) "
            "AND COALESCE(engine,'linear') = 'linear' "
            "AND (? = 1 OR archived_at IS NULL) "
            f"AND (? IS NULL OR {status_expression} = ?) "
            "AND (? IS NULL OR workflow_id = ?) "
            "AND (? IS NULL OR project_id = ?) "
            "ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*filters, safe_limit, safe_offset),
        ).fetchall()
        return {"items": [_job_payload(r) for r in rows], "total": _as_int(total), "limit": safe_limit, "offset": safe_offset}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: int, user: dict[str, Any] = Depends(current_user)):
        """One job with its execution state (plus worktree state for repo jobs)."""
        return _job_payload(_job_or_404(job_id, user))

    @app.get("/api/jobs/{job_id}/diff")
    def get_job_diff(job_id: int, user: dict[str, Any] = Depends(current_user)):
        """The repo job's before/after change (worktree branch vs its base):
        per-file status + unified patch, the shape the slice-4 review UI
        renders. After a merge, the same change read off the base branch."""
        _job_or_404(job_id, user)
        wt = worktrees.job_worktree_row(db(), job_id)
        if not wt or wt["status"] == "discarded":
            raise HTTPException(status_code=409, detail="job has no worktree - not a repo job, or it has not started yet")
        try:
            diff = worktrees.job_diff(wt)
        except worktrees.WorktreeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {
            "job_id": job_id,
            "branch": wt["branch"],
            "base_branch": wt["base_branch"],
            "worktree_status": wt["status"],
            **diff,
        }

    @app.post("/api/jobs/{job_id}/push")
    def push_job(job_id: int, user: dict[str, Any] = Depends(current_user)):
        """Retry (or run) the T9 push-after-merge for a merged repo job -
        either engine, since plans share the job row. Authorized when a prior
        push attempt was recorded (the blocker card's retry action) or the
        area's toggle is currently ON; a merged-locally job with the toggle
        off stays local - the guardrail is push only on explicit opt-in."""
        _job_or_404(job_id, user)
        wt = worktrees.job_worktree_row(db(), job_id)
        if not wt or wt["status"] != "merged":
            raise HTTPException(status_code=409, detail="nothing to push - the job's changes are not merged locally")
        if wt["push_status"] is None and not repo_remote.push_toggle_on(db(), wt["area_id"]):
            raise HTTPException(status_code=409, detail="push after merge is off for this code area - turn it on in the project's container settings")
        result = repo_remote.push_merged_branch(db(), wt)
        return {"job_id": job_id, **result, "worktree": worktrees.worktree_payload(worktrees.job_worktree_row(db(), job_id))}

    @app.post("/api/jobs/{job_id}/approve")
    def approve_job(job_id: int, payload: JobApproveRequest | None = None, user: dict[str, Any] = Depends(current_user)):
        job = _job_or_404(job_id, user)
        pending_decision = master_decisions.pending_decision_for_job(db(), job_id)
        if pending_decision:
            raise HTTPException(
                status_code=409,
                detail=master_decisions.pending_decision_conflict(
                    int(pending_decision["id"])
                ),
            )
        if job["status"] != "review":
            return _job_payload(job)  # nothing to approve; idempotent
        if not job["session_id"]:
            raise HTTPException(status_code=409, detail="job session missing")
        steps = _decode_json(job["steps_state"] or "[]")
        idx = _as_int(job["current_step_idx"])
        # Optional "edit & continue": replace the reviewed step's output before resuming.
        if payload and payload.edited_output is not None and 0 <= idx < len(steps):
            steps[idx]["output_summary"] = payload.edited_output
        if idx + 1 < len(steps):
            nxt = idx + 1
            profile = profile_for_user(None, user)
            inputs = _decode_json(job["input"]) if job["input"] else {}
            prompt = wf.build_step_prompt(steps[nxt], nxt, len(steps), inputs)
            conn = db()
            notify_sessions: set[int] = set()
            with app.state.db_lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    pending_decision = master_decisions.pending_decision_for_job(
                        conn, job_id
                    )
                    if pending_decision:
                        raise HTTPException(
                            status_code=409,
                            detail=master_decisions.pending_decision_conflict(
                                int(pending_decision["id"])
                            ),
                        )
                    # Mid-workflow gate cleared. Claim review->running and enqueue the
                    # next run atomically so a failed insert cannot strand the job.
                    claimed = conn.execute(
                        "UPDATE jobs SET status='running', current_step_idx=?, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='review'",
                        (nxt, job_id),
                    )
                    if claimed.rowcount == 0:
                        conn.execute("ROLLBACK")
                        return _job_payload(_job_or_404(job_id, user))  # another approve already resumed it
                    cur = conn.execute(
                        "INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home) "
                        "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
                        (job["session_id"], job["project_id"], user["id"], profile["id"], profile["runner_id"], prompt, profile["default_model"], profile["hermes_home"]),
                    )
                    run_id = _as_int(cur.lastrowid)
                    steps[nxt]["status"] = "running"
                    steps[nxt]["run_id"] = run_id
                    steps[nxt]["started_at"] = iso_now()
                    conn.execute("UPDATE jobs SET steps_state=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (json.dumps(steps), job_id))
                    task_event = append_task_update(
                        conn,
                        job_id=job_id,
                        mutation="review_approved",
                    )
                    notify_sessions.add(task_event["session_id"])
                    conn.execute("COMMIT")
                except Exception:
                    _rollback(conn)
                    raise
            for session_id in notify_sessions:
                app.state.hub.notify(session_id)
            _process_task_projection(task_event)
            app.state.worker.add_event(run_id, job["session_id"], job["project_id"], "run.queued", {"runner": profile["runner_id"], "job": job_id})
        else:
            # Repo job (slice 2): the final approve is the merge
            # point (T1 local-first). Claim a durable approval generation before
            # any Git side effect so decision creation cannot land mid-merge;
            # never hold db_lock across external Git work.
            wt = worktrees.job_worktree_row(db(), job_id)
            needs_git_merge = bool(
                wt and wt["status"] in ("active", "conflict", "merging")
            )
            # Any worktree-backed final approve takes a durable intent so merge
            # and decision creation stay mutually exclusive. Already-merged rows
            # resume finalize for the live generation without merging again.
            use_approval_intent = bool(
                wt is not None
                and wt["status"] in ("active", "conflict", "merging", "merged")
            )
            approval_intent = None
            resume_merged = False
            if use_approval_intent:
                conn = db()
                with app.state.db_lock:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        approval_intent, resume_merged = (
                            master_decisions.claim_final_approval_intent(
                                conn,
                                job_id=job_id,
                                actor_user_id=int(user["id"]),
                                allow_resume_merged=True,
                            )
                        )
                        conn.execute("COMMIT")
                    except master_decisions.MasterDecisionError as exc:
                        _rollback(conn)
                        if exc.code == "master_decision_pending":
                            pending = master_decisions.pending_decision_for_job(
                                db(), job_id
                            )
                            detail = (
                                master_decisions.pending_decision_conflict(
                                    int(pending["id"])
                                )
                                if pending is not None
                                else {
                                    "code": exc.code,
                                    "message": str(exc),
                                }
                            )
                        else:
                            detail = {
                                "code": exc.code,
                                "message": str(exc),
                            }
                        raise HTTPException(
                            status_code=exc.status_code, detail=detail
                        ) from exc
                    except Exception:
                        _rollback(conn)
                        raise
                if needs_git_merge and not resume_merged:
                    try:
                        merged = worktrees.merge_job_worktree(db(), job, wt)
                    except worktrees.WorktreeError as exc:
                        conn = db()
                        with app.state.db_lock:
                            conn.execute("BEGIN IMMEDIATE")
                            try:
                                master_decisions.release_final_approval_intent(
                                    conn,
                                    job_id=job_id,
                                    generation=int(
                                        approval_intent["generation"]
                                    ),
                                    error=str(exc),
                                )
                                conn.execute("COMMIT")
                            except Exception:
                                _rollback(conn)
                                raise
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                "merge blocked - job stays in review: "
                                f"{exc}"
                            ),
                        ) from exc
                    try:
                        repo_remote.push_after_merge(db(), merged)
                    except Exception:
                        logging.getLogger("proxima.work").exception(
                            "push after merge failed unexpectedly "
                            "(job stays merged)"
                        )
            # Final review, Task invalidation, and deliverable verdict commit
            # together so every reader observes one lifecycle state.
            conn = db()
            notify_sessions: set[int] = set()
            with app.state.db_lock:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if approval_intent is not None:
                        if not master_decisions.intent_is_live_generation(
                            conn,
                            job_id=job_id,
                            generation=int(approval_intent["generation"]),
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail={
                                    "code": "final_approval_generation_mismatch",
                                    "message": (
                                        "Final approval generation is no longer "
                                        "live; retry approve if the Task is still "
                                        "in review"
                                    ),
                                },
                            )
                    else:
                        pending_decision = (
                            master_decisions.pending_decision_for_job(
                                conn, job_id
                            )
                        )
                        if pending_decision:
                            raise HTTPException(
                                status_code=409,
                                detail=master_decisions.pending_decision_conflict(
                                    int(pending_decision["id"])
                                ),
                            )
                    claimed = conn.execute(
                        "UPDATE jobs SET status='done', "
                        "finished_at=CURRENT_TIMESTAMP, "
                        "updated_at=CURRENT_TIMESTAMP "
                        "WHERE id=? AND status='review'",
                        (job_id,),
                    )
                    if claimed.rowcount == 0:
                        if approval_intent is not None:
                            master_decisions.release_final_approval_intent(
                                conn,
                                job_id=job_id,
                                generation=int(approval_intent["generation"]),
                                error="task left review before finalize",
                            )
                            conn.execute("COMMIT")
                        else:
                            conn.execute("ROLLBACK")
                        return _job_payload(_job_or_404(job_id, user))
                    conn.execute(
                        "UPDATE jobs SET steps_state=?, "
                        "updated_at=CURRENT_TIMESTAMP WHERE id=?",
                        (json.dumps(steps), job_id),
                    )
                    # One status, two doors (T4): approving the job
                    # auto-approves its deliverable records.
                    try:
                        artifact_registry.approve_records_for_job(conn, job_id)
                    except Exception:
                        logging.getLogger("proxima.work").exception(
                            "registry approve sync failed (non-fatal)"
                        )
                    task_event = append_task_update(
                        conn,
                        job_id=job_id,
                        mutation="review_approved",
                    )
                    notify_sessions.add(task_event["session_id"])
                    if approval_intent is not None:
                        if not master_decisions.finalize_final_approval_intent(
                            conn,
                            job_id=job_id,
                            generation=int(approval_intent["generation"]),
                        ):
                            raise HTTPException(
                                status_code=409,
                                detail={
                                    "code": "final_approval_generation_mismatch",
                                    "message": (
                                        "Final approval generation changed during "
                                        "finalize"
                                    ),
                                },
                            )
                    conn.execute("COMMIT")
                except Exception:
                    _rollback(conn)
                    raise
            for session_id in notify_sessions:
                app.state.hub.notify(session_id)
            _process_task_projection(task_event)
            app.state.task_delegation.prerequisite_changed(
                job_id, connection=conn
            )
        return _job_payload(_job_or_404(job_id, user))

    @app.post("/api/jobs/{job_id}/reject")
    def reject_job(job_id: int, payload: JobRejectRequest, user: dict[str, Any] = Depends(current_user)):
        """The review surface's other door (slice 4, T1): rejecting a job at
        review marks it failed with the owner's one-line why, and for a repo
        job tears down its isolated worktree WITHOUT merging - the primary
        tree never sees the discarded change. Either engine: the row-level
        verdict is the same for a classic task and a graph plan."""
        job = _job_or_404(job_id, user)
        if job["status"] != "review":
            raise HTTPException(status_code=409, detail="only a job waiting for review can be rejected")
        # Claim first (this is the review verdict mutex - a concurrent approve
        # and reject cannot both win), settle linked Master decisions in the
        # same transition so Attention cannot stay open on a dead Task, then
        # tear down after commit.
        conn = db()
        notify_sessions: set[int] = set()
        settled_decision_ids: list[int] = []
        with app.state.db_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                claimed = conn.execute(
                    "UPDATE jobs SET status='failed', rejected_reason=?, "
                    "finished_at=CURRENT_TIMESTAMP, "
                    "updated_at=CURRENT_TIMESTAMP "
                    "WHERE id=? AND status='review'",
                    (payload.reason, job_id),
                )
                if claimed.rowcount == 0:
                    conn.execute("ROLLBACK")
                    raise HTTPException(
                        status_code=409,
                        detail="job is no longer waiting for review",
                    )
                live_intent = master_decisions.live_final_approval_for_job(
                    conn, job_id
                )
                if live_intent is not None:
                    master_decisions.release_final_approval_intent(
                        conn,
                        job_id=job_id,
                        generation=int(live_intent["generation"]),
                        error="task rejected during final approval",
                    )
                task_event = append_task_update(
                    conn,
                    job_id=job_id,
                    mutation="review_rejected",
                )
                notify_sessions.add(task_event["session_id"])
                settled_decision_ids = master_decisions.settle_open_decisions_for_job(
                    conn,
                    job_id=job_id,
                    actor_user_id=user.get("id"),
                    reason=payload.reason,
                )
                conn.execute("COMMIT")
            except Exception:
                _rollback(conn)
                raise
        for session_id in notify_sessions:
            app.state.hub.notify(session_id)
        _process_task_projection(task_event)
        master_decisions.project_settled_decisions(app, settled_decision_ids)
        # Flag-independent, like delete: a flag flip must not orphan a
        # worktree. Cleanup trouble is logged, not raised - the verdict stands
        # either way and discard_job_worktree is idempotent on retry.
        try:
            worktrees.discard_job_worktree(db(), job_id)
        except worktrees.WorktreeError:
            logging.getLogger("proxima.worktrees").exception(
                "job %s worktree cleanup failed (job rejected anyway)", job_id
            )
        app.state.task_delegation.prerequisite_changed(
            job_id, connection=conn
        )
        return _job_payload(_job_or_404(job_id, user))

    # Global Attention applies review verdicts through these proven services so
    # artifact approval and worktree cleanup cannot drift from the Tasks flow.
    app.state.master_approve_job = approve_job
    app.state.master_reject_job = reject_job

    @app.post("/api/jobs/{job_id}/satpam/{intervention_id}/approve")
    def approve_satpam_restart(job_id: int, intervention_id: int, user: dict[str, Any] = Depends(current_user)):
        """Approve a satpam restart-clean of a REPO job (slice 12, T10 rung b):
        discarding a worktree is destructive, so the satpam only queued the
        card - this is the owner's explicit go. The worktree is re-cut fresh
        and the stuck work goes back through the dispatcher. A refused cut
        (dirty repo, detached HEAD) leaves the card pending with the reason."""
        _job_or_404(job_id, user)
        try:
            app.state.worker.satpam.execute_restart(job_id, intervention_id)
        except satpam.SatpamRestartError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return _job_payload(_job_or_404(job_id, user))

    @app.post("/api/jobs/{job_id}/satpam/{intervention_id}/dismiss")
    def dismiss_satpam_restart(job_id: int, intervention_id: int, user: dict[str, Any] = Depends(current_user)):
        """Decline a pending satpam restart: the job keeps running as-is (the
        continuation cap stays the backstop) and the card is closed."""
        _job_or_404(job_id, user)
        updated = db().execute(
            "UPDATE satpam_interventions SET status = ?, resolved_at = CURRENT_TIMESTAMP "
            "WHERE id = ? AND job_id = ? AND action = ? AND status = ?",
            (satpam.STATUS_DISMISSED, intervention_id, job_id, satpam.ACTION_RESTART, satpam.STATUS_PENDING),
        ).rowcount
        if not updated:
            raise HTTPException(status_code=409, detail="this restart is no longer pending")
        return _job_payload(_job_or_404(job_id, user))

    @app.delete("/api/jobs/{job_id}")
    def delete_job(job_id: int, user: dict[str, Any] = Depends(current_user)):
        job = _job_or_404(job_id, user)
        dependents = db().execute(
            "SELECT jobs.id, jobs.title FROM task_dependencies "
            "JOIN jobs ON jobs.id = task_dependencies.task_id "
            "WHERE task_dependencies.depends_on_task_id = ? "
            "ORDER BY jobs.id LIMIT 20",
            (job_id,),
        ).fetchall()
        if dependents:
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "task_has_dependents",
                    "message": (
                        "Delete dependent Tasks first; this Task is still required "
                        "by " + ", ".join(
                            f"#{row['id']} {row['title']}" for row in dependents
                        )
                    ),
                    "dependent_task_ids": [row["id"] for row in dependents],
                },
            )
        # Remove the run record + its threads (messages/runs/events cascade). Produced
        # artifacts (Design Studio designs, project files) are deliverables and are
        # deliberately left in place. "Threads" is plural for a graph job: every node
        # runs in its own session tied to the job by sessions.job_id, and that FK is
        # ON DELETE SET NULL — without sweeping them here they would linger as orphans.
        session_rows = db().execute(
            "SELECT id FROM sessions WHERE job_id = ? OR id = ?",
            (job_id, job["session_id"] or 0),
        ).fetchall()
        session_ids = [_as_int(r["id"]) for r in session_rows]
        for session_id in session_ids:
            active = db().execute(
                "SELECT id, project_id FROM runs WHERE session_id = ? AND status IN ('queued','running')",
                (session_id,),
            ).fetchall()
            db().execute(
                "UPDATE runs SET status='cancelled', finished_at=CURRENT_TIMESTAMP "
                "WHERE session_id = ? AND status IN ('queued','running')",
                (session_id,),
            )
            for r in active:
                app.state.worker.add_event(_as_int(r["id"]), session_id, r["project_id"], "run.cancelled", {})
                app.state.worker.cancel(_as_int(r["id"]))
            db().execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        # Repo job worktree (slice 2): tear down the isolated worktree + branch
        # (never the primary tree). Deliberately flag-independent so a flag
        # flip can't orphan a worktree; a job without one is a no-op. Cleanup
        # trouble is logged, not raised - it must not block the delete.
        try:
            worktrees.discard_job_worktree(db(), job_id)
        except worktrees.WorktreeError:
            logging.getLogger("proxima.worktrees").exception("job %s worktree cleanup failed (job deleted anyway)", job_id)
        conn = db()
        notify_sessions: list[int] = []
        with app.state.db_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                # Settle + project while the Task row still exists so the durable
                # Master audit payload materializes task identity before the
                # requesting_job FK is nulled by ON DELETE SET NULL.
                settled_decision_ids = master_decisions.settle_open_decisions_for_job(
                    conn,
                    job_id=job_id,
                    actor_user_id=user.get("id"),
                    reason="Task deleted",
                )
                notify_sessions = master_decisions.project_settled_decisions(
                    app,
                    settled_decision_ids,
                    conn=conn,
                    external_transaction=True,
                )
                conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        for session_id in set(notify_sessions):
            app.state.hub.notify(session_id)
        return {"ok": True, "id": job_id}

    # --- Schedules (recurring workflow triggers / cron) ---

    def _schedule_payload(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        bindings = schedule_policy.decode_bindings(d.get("input"))
        d["input"] = bindings
        d["bindings"] = bindings
        d["enabled"] = bool(d.get("enabled"))
        d["timezone"] = d.get("timezone") or schedule_policy.local_timezone_name()
        workflow = db().execute(
            "SELECT graph, inputs FROM workflows WHERE id = ?",
            (d["workflow_id"],),
        ).fetchone()
        if workflow:
            d.update(schedule_policy.readiness_payload(dict(workflow), bindings))
        else:
            d.update(
                {
                    "ready": False,
                    "unresolved_inputs": [],
                    "unresolved_labels": [],
                }
            )
        return d

    def _requested_schedule_bindings(
        bindings: dict[str, Any] | None, legacy_input: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if (
            bindings is not None
            and legacy_input is not None
            and bindings != legacy_input
        ):
            raise HTTPException(
                status_code=422,
                detail="send schedule bindings once, using 'bindings' rather than conflicting 'input'",
            )
        return bindings if bindings is not None else legacy_input

    def _schedule_or_404(schedule_id: int, user: dict[str, Any]) -> sqlite3.Row:
        row = db().execute("SELECT * FROM schedules WHERE id = ?", (schedule_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="schedule not found")
        return row

    @app.post("/api/schedules")
    def create_schedule(payload: ScheduleCreateRequest, user: dict[str, Any] = Depends(current_user)):
        if not wf.cron_valid(payload.cron):
            raise HTTPException(status_code=422, detail="invalid cron — need 5 valid fields (min hour dom mon dow)")
        if not schedule_policy.timezone_valid(payload.timezone):
            raise HTTPException(
                status_code=422,
                detail="invalid schedule timezone; use an IANA name such as UTC or Asia/Jakarta",
            )
        wfrow = _any_workflow_or_404(payload.workflow_id, user)
        bindings = _requested_schedule_bindings(payload.bindings, payload.input) or {}
        if payload.enabled and schedule_policy.unresolved_required_inputs(
            dict(wfrow), bindings
        ):
            raise HTTPException(
                status_code=422,
                detail=schedule_policy.missing_sources_detail(dict(wfrow), bindings),
            )
        if payload.project_id is not None and payload.project_id != wfrow["project_id"]:
            raise HTTPException(
                status_code=422,
                detail="a schedule must run in its workflow's owning project",
            )
        sched_project = wfrow["project_id"]
        cur = db().execute(
            "INSERT INTO schedules(workflow_id, project_id, cron, timezone, input, "
            "overlap_policy, enabled, created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                payload.workflow_id,
                sched_project,
                payload.cron,
                payload.timezone,
                json.dumps(bindings, ensure_ascii=False),
                payload.overlap_policy,
                1 if payload.enabled else 0,
                user["id"],
            ),
        )
        return _schedule_payload(_schedule_or_404(_as_int(cur.lastrowid), user))

    @app.get("/api/schedules")
    def list_schedules(workflow_id: int | None = None, user: dict[str, Any] = Depends(current_user)):
        if workflow_id is None:
            rows = db().execute(
                "SELECT * FROM schedules WHERE (created_by = ? OR project_id IN "
                "(SELECT id FROM projects WHERE owner_user_id = ?)) ORDER BY id DESC",
                (user["id"], user["id"]),
            ).fetchall()
        else:
            rows = db().execute(
                "SELECT * FROM schedules WHERE (created_by = ? OR project_id IN "
                "(SELECT id FROM projects WHERE owner_user_id = ?)) "
                "AND workflow_id = ? ORDER BY id DESC",
                (user["id"], user["id"], workflow_id),
            ).fetchall()
        return [_schedule_payload(r) for r in rows]

    @app.patch("/api/schedules/{schedule_id}")
    def update_schedule(schedule_id: int, payload: ScheduleUpdateRequest, user: dict[str, Any] = Depends(current_user)):
        row = _schedule_or_404(schedule_id, user)
        if payload.cron is not None and not wf.cron_valid(payload.cron):
            raise HTTPException(status_code=422, detail="invalid cron — need 5 valid fields (min hour dom mon dow)")
        if payload.timezone is not None and not schedule_policy.timezone_valid(
            payload.timezone
        ):
            raise HTTPException(
                status_code=422,
                detail="invalid schedule timezone; use an IANA name such as UTC or Asia/Jakarta",
            )
        requested_bindings = _requested_schedule_bindings(
            payload.bindings, payload.input
        )
        merged_bindings = (
            requested_bindings
            if requested_bindings is not None
            else schedule_policy.decode_bindings(row["input"])
        )
        merged_enabled = (
            payload.enabled if payload.enabled is not None else bool(row["enabled"])
        )
        workflow = _any_workflow_or_404(row["workflow_id"], user)
        if merged_enabled and schedule_policy.unresolved_required_inputs(
            dict(workflow), merged_bindings
        ):
            raise HTTPException(
                status_code=422,
                detail=schedule_policy.missing_sources_detail(
                    dict(workflow), merged_bindings
                ),
            )
        enabled = (1 if payload.enabled else 0) if payload.enabled is not None else None
        schedule_input = (
            json.dumps(requested_bindings, ensure_ascii=False)
            if requested_bindings is not None
            else None
        )
        if any(value is not None for value in (
            payload.cron,
            payload.timezone,
            payload.overlap_policy,
            enabled,
            schedule_input,
        )):
            db().execute(
                "UPDATE schedules SET cron=COALESCE(?,cron), "
                "timezone=COALESCE(?,timezone), "
                "overlap_policy=COALESCE(?,overlap_policy), enabled=COALESCE(?,enabled), "
                "input=COALESCE(?,input), updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (
                    payload.cron,
                    payload.timezone,
                    payload.overlap_policy,
                    enabled,
                    schedule_input,
                    schedule_id,
                ),
            )
        return _schedule_payload(_schedule_or_404(schedule_id, user))

    @app.post("/api/schedules/{schedule_id}/run")
    def run_schedule(schedule_id: int, user: dict[str, Any] = Depends(current_user)):
        """Fire a schedule now, without waiting for its cron.

        Goes through the scheduler's own spawn, so what runs is what the cron would
        have run — same workflow, project, profile and stored input. A disabled
        schedule still runs: 'enabled' governs the tick, and the whole point here is
        to try a schedule before trusting it to fire on its own.
        """
        row = _schedule_or_404(schedule_id, user)
        sched = dict(row)
        workflow = _any_workflow_or_404(sched["workflow_id"], user)
        bindings = schedule_policy.decode_bindings(sched.get("input"))
        if schedule_policy.unresolved_required_inputs(dict(workflow), bindings):
            raise HTTPException(
                status_code=409,
                detail=schedule_policy.missing_sources_detail(
                    dict(workflow), bindings
                ),
            )
        # Honour the stored overlap policy, but say so. Silently doing nothing is the
        # one thing a "run now" button must never do.
        if sched["overlap_policy"] == "skip" and scheduler.schedule_has_active_job(app, schedule_id):
            raise HTTPException(
                status_code=409,
                detail="this schedule already has a run in flight and its overlap policy is 'skip' — wait for it to finish, or set overlap to 'allow'",
            )
        job_id = scheduler.run_schedule_now(app, sched)
        if job_id is None:
            raise HTTPException(
                status_code=409,
                detail="schedule could not run — its workflow is not active, has no steps, or has no agent profile",
            )
        return _job_payload(_job_or_404(job_id, user))

    @app.delete("/api/schedules/{schedule_id}")
    def delete_schedule(schedule_id: int, user: dict[str, Any] = Depends(current_user)):
        _schedule_or_404(schedule_id, user)
        db().execute("DELETE FROM schedules WHERE id = ?", (schedule_id,))
        return {"ok": True, "id": schedule_id}
