"""Master desk, settings, checkpoints, turn restore, and global attention routes."""

from __future__ import annotations

import json
from typing import Any

from fastapi import Depends, HTTPException

from .. import (
    app_settings,
    container_registry,
    master_decisions,
    master_focus,
    notifications,
    refusals,
    satpam,
    turn_restore,
)
from ..master_runtime import (
    MasterToolError,
    master_capacity,
    master_parallel_limit,
    ensure_master_identity,
)
from ..job_checkpoints import (
    CheckpointError,
    checkpoint_payload,
    list_checkpoints,
    restore_checkpoint,
    restore_impact,
)
from ..master_persistence import (
    MasterPersistenceError,
    canonical_job_payload,
)
from ..runner_specs import (
    RUNNER_SPECS,
    master_runner_conformance,
    runner_is_selectable,
)
from ..run_projection import canonicalize_api_timestamps
from ..schemas import GraphScriptApproveRequest, JobRejectRequest
from ..task_state_events import append_task_update, enqueue_master_recovery


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        raise HTTPException(
            status_code=422, detail="expected an integer, got a boolean"
        )
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(status_code=422, detail="expected an integer") from exc


def _json(value: Any, fallback: Any) -> Any:
    try:
        return json.loads(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return fallback


def register(app, deps):
    db = deps["db"]
    current_user = deps["current_user"]
    create_profile_for = deps["create_profile_for"]
    session_payload = deps["session_payload"]

    def _identity(user: dict[str, Any]):
        try:
            return ensure_master_identity(
                db(),
                user,
                create_profile_for=create_profile_for,
                managed_profiles_root=app.state.config["hermes_profiles_root"],
            )
        except (MasterToolError, MasterPersistenceError) as exc:
            code = (
                exc.code
                if isinstance(exc, MasterToolError)
                else "master_identity_inconsistent"
            )
            raise HTTPException(
                status_code=409,
                detail={"code": code, "message": str(exc)},
            ) from exc

    def _require_conforming_runner(runner_id: str) -> None:
        conforming, reason = master_runner_conformance(runner_id)
        if conforming:
            return
        spec = RUNNER_SPECS.get(runner_id)
        display_name = spec.display_name if spec else runner_id
        # The rejection itself is untouched - Master only ever runs on a runner
        # that proves the chat-only boundary. What the owner gets back now also
        # says how to get out of it (prune B5, #133).
        raise HTTPException(
            status_code=409,
            detail=refusals.refusal_detail(
                "master_runner_not_conforming",
                f"{display_name} cannot run Master because its {reason}",
                runner_id=runner_id,
            ),
        )

    def _owned_container(container_id: Any, user: dict[str, Any]):
        resolved = _as_int(container_id)
        row = (
            db()
            .execute(
                "SELECT id FROM projects "
                "WHERE id = ? AND owner_user_id = ? AND archived_at IS NULL",
                (resolved, user["id"]),
            )
            .fetchone()
        )
        if row is None:
            raise HTTPException(
                status_code=422,
                detail="Master target Container is not available",
            )
        return row

    def _message_context(
        payload: dict[str, Any],
        user: dict[str, Any],
        focus_container_id: int | None,
    ) -> dict[str, Any]:
        focus = payload.get("focus")
        target = payload.get("target")
        if focus is None:
            focus = {"mode": "fleet"}
        if target is None:
            target = {"mode": "auto"}
        if not isinstance(focus, dict) or not isinstance(target, dict):
            raise HTTPException(
                status_code=422,
                detail="Master Focus and target must be objects",
            )

        focus_mode = focus.get("mode")
        if focus_mode not in {"fleet", "container"}:
            raise HTTPException(status_code=422, detail="unknown Master Focus mode")
        focus_container = None
        if focus_mode == "container":
            focus_container = _owned_container(focus.get("container_id"), user)
        elif focus.get("container_id") is not None:
            raise HTTPException(
                status_code=422,
                detail="Fleet Focus cannot include a Container",
            )

        target_mode = target.get("mode")
        if target_mode not in {"auto", "explicit"}:
            raise HTTPException(status_code=422, detail="unknown Master target mode")
        target_container = None
        target_area_id = None
        if target_mode == "explicit":
            target_container = _owned_container(target.get("container_id"), user)
            if target.get("area_id") is not None:
                target_area_id = _as_int(target["area_id"])
                area = (
                    db()
                    .execute(
                        "SELECT id FROM project_areas "
                        "WHERE id = ? AND project_id = ? AND source != 'excluded'",
                        (target_area_id, target_container["id"]),
                    )
                    .fetchone()
                )
                if area is None:
                    raise HTTPException(
                        status_code=422,
                        detail="Master target Area is not in the selected Container",
                    )
        elif (
            target.get("container_id") is not None or target.get("area_id") is not None
        ):
            raise HTTPException(
                status_code=422,
                detail="Automatic Master routing cannot include an explicit target",
            )

        # Focus is server-owned.  The legacy per-message focus field remains
        # validated for compatibility, but cannot overwrite durable Focus.
        if focus_container_id is not None:
            focus_mode = "container"
            focus_container = {"id": focus_container_id}
        else:
            focus_mode = "fleet"
            focus_container = None

        context = {
            "focus_mode": focus_mode,
            "focus_container_id": (
                _as_int(focus_container["id"]) if focus_container is not None else None
            ),
            "target_mode": target_mode,
            "target_container_id": (
                _as_int(target_container["id"])
                if target_container is not None
                else None
            ),
            "target_area_id": target_area_id,
        }
        return context

    def _focus_http_error(exc: master_focus.MasterFocusError) -> HTTPException:
        return HTTPException(
            status_code=409 if exc.code == "focus_version_conflict" else 422,
            detail={"code": exc.code, "message": str(exc)},
        )

    def _decision_http_error(
        exc: master_decisions.MasterDecisionError,
    ) -> HTTPException:
        return HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        )

    def _master_job_payload(row) -> dict[str, Any]:
        data = dict(row)
        data["input"] = _json(data.get("input"), {})
        data["steps_state"] = _json(data.get("steps_state"), [])
        run = (
            db()
            .execute(
                "SELECT status FROM runs WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (data.get("session_id"),),
            )
            .fetchone()
        )
        data["run_status"] = run["status"] if run else None
        project = (
            db()
            .execute(
                "SELECT slug, name FROM projects WHERE id = ?",
                (data.get("project_id"),),
            )
            .fetchone()
        )
        data["project_slug"] = project["slug"] if project else None
        data["project_name"] = project["name"] if project else None
        canonical = canonical_job_payload(data, connection=db())
        if data.get("status") == "running" and data["run_status"] == "queued":
            canonical["desk_status"] = "queued"
        else:
            canonical["desk_status"] = canonical["run_projection"]["status"]
        return canonical

    @app.get("/api/master/desk")
    def get_master_desk(user: dict[str, Any] = Depends(current_user)):
        profile, session = _identity(user)
        event_cursor = (
            db()
            .execute(
                "SELECT COALESCE(MAX(id), 0) AS id FROM events WHERE session_id = ?",
                (session["id"],),
            )
            .fetchone()["id"]
        )
        rows = (
            db()
            .execute(
                "SELECT * FROM jobs WHERE origin_master_session_id = ? AND archived_at IS NULL "
                "ORDER BY CASE status WHEN 'running' THEN 0 WHEN 'queued' THEN 1 WHEN 'review' THEN 2 ELSE 3 END, id DESC LIMIT 100",
                (session["id"],),
            )
            .fetchall()
        )
        jobs = [_master_job_payload(row) for row in rows]
        attention = [
            item
            for item in _attention_items(user)
            if item["kind"].startswith("master_")
            or item.get("target", {}).get("origin_master_session_id") == session["id"]
        ]
        master_run = (
            db()
            .execute(
                "SELECT id, status FROM runs WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (session["id"],),
            )
            .fetchone()
        )
        return canonicalize_api_timestamps(
            {
                "session": session_payload(session),
                "master_run": dict(master_run) if master_run else None,
                "event_cursor": event_cursor,
                "backing_runner": profile["runner_id"],
                "jobs": jobs,
                "unattended": app_settings.get_master_settings(db())["unattended"],
                "budgets": app_settings.get_master_settings(db()),
                "capacity": master_capacity(
                    db(),
                    session["id"],
                    max_parallel=master_parallel_limit(app.state.config),
                ),
                "attention": attention,
                "decisions": master_decisions.list_decisions(
                    db(),
                    owner_user_id=_as_int(user["id"]),
                    master_session_id=_as_int(session["id"]),
                ),
                "checkpoints": list_checkpoints(
                    db(), origin_master_session_id=session["id"]
                ),
                "focus": master_focus.state_payload(db(), session["id"]),
            }
        )

    @app.post("/api/master/messages", status_code=202)
    def create_master_message(
        payload: dict[str, Any], user: dict[str, Any] = Depends(current_user)
    ):
        profile, session = _identity(user)
        _require_conforming_runner(str(profile["runner_id"]))
        content = str(payload.get("content") or "").strip()
        if not content:
            raise HTTPException(status_code=422, detail="content is required")
        if len(content) > 50_000:
            raise HTTPException(status_code=422, detail="content is too long")
        # Preserve validation precedence: malformed explicit scopes are rejected
        # even if a previous turn is currently active.
        _message_context(payload, user, None)
        conn = db()
        focus_changed = False
        with app.state.db_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                reconciled = master_focus.apply_pending_if_idle(
                    conn,
                    master_session_id=session["id"],
                )
                focus_changed = reconciled is not None
                active = conn.execute(
                    "SELECT id FROM runs WHERE session_id = ? AND status IN ('queued','running') ORDER BY id LIMIT 1",
                    (session["id"],),
                ).fetchone()
                if active:
                    raise HTTPException(
                        status_code=409, detail="Master is already working on a turn"
                    )
                focus = master_focus.state_payload(conn, session["id"])
                # An explicit target is a Focus transition and enqueue in one
                # transaction.  It never builds a prompt from the old epoch.
                requested_target = (
                    payload.get("target")
                    if isinstance(payload.get("target"), dict)
                    else {}
                )
                target_container_id = (
                    requested_target.get("container_id")
                    if requested_target.get("mode") == "explicit"
                    else None
                )
                if target_container_id is not None:
                    target_container = _owned_container(target_container_id, user)
                    target_id = _as_int(target_container["id"])
                    if focus["current_container_id"] != target_id:
                        focus = master_focus.change_focus(
                            conn,
                            master_session_id=session["id"],
                            container_id=target_id,
                            expected_version=focus["version"],
                        )
                        focus_changed = focus_changed or bool(focus.get("changed"))
                context = _message_context(payload, user, focus["current_container_id"])
                message_cur = conn.execute(
                    "INSERT INTO messages(session_id, role, content, author) "
                    "VALUES (?, 'user', ?, ?)",
                    (session["id"], content, user["username"]),
                )
                message_id = _as_int(message_cur.lastrowid)
                master_focus.stamp_message(
                    conn,
                    message_id=message_id,
                    focus_epoch_id=focus["current_epoch_id"],
                )
                conn.execute(
                    "INSERT INTO master_message_context("
                    "message_id, focus_mode, focus_container_id, target_mode, "
                    "target_container_id, target_area_id"
                    ") VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        message_id,
                        context["focus_mode"],
                        context["focus_container_id"],
                        context["target_mode"],
                        context["target_container_id"],
                        context["target_area_id"],
                    ),
                )
                cur = conn.execute(
                    "INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, kind, status, prompt, model, hermes_home, focus_epoch_id) "
                    "VALUES (?, NULL, ?, ?, ?, 'master', 'queued', ?, ?, ?, ?)",
                    (
                        session["id"],
                        user["id"],
                        profile["id"],
                        profile["runner_id"],
                        content,
                        profile["default_model"],
                        profile["hermes_home"],
                        focus["current_epoch_id"],
                    ),
                )
                run_id = _as_int(cur.lastrowid)
                conn.execute(
                    "UPDATE messages SET run_id = ? WHERE id = ?",
                    (run_id, message_id),
                )
                conn.execute(
                    "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (session["id"],),
                )
                conn.execute("COMMIT")
            except master_focus.MasterFocusError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise _focus_http_error(exc) from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        if focus_changed:
            app.state.hub.notify(session["id"])
        message = (
            db()
            .execute(
                "SELECT id, role, content, author, run_id, created_at "
                "FROM messages WHERE id = ?",
                (message_id,),
            )
            .fetchone()
        )
        app.state.worker.add_event(
            run_id,
            session["id"],
            None,
            "run.queued",
            {"runner": profile["runner_id"], "master": True},
        )
        return {
            "run_id": run_id,
            "session_id": session["id"],
            "status": "queued",
            "message": {**dict(message), "master_target": context},
            "focus": {
                key: focus[key]
                for key in (
                    "current_epoch_id",
                    "current_container_id",
                    "pending_container_id",
                    "pending",
                    "version",
                )
            },
        }

    @app.put("/api/master/focus")
    def put_master_focus(
        payload: dict[str, Any], user: dict[str, Any] = Depends(current_user)
    ):
        _profile, session = _identity(user)
        if "version" not in payload:
            raise HTTPException(status_code=422, detail="Focus version is required")
        container_id = payload.get("container_id")
        if container_id is not None:
            container_id = _as_int(container_id)
        conn = db()
        with app.state.db_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                container = (
                    _owned_container(container_id, user)
                    if container_id is not None
                    else None
                )
                resolved_container_id = (
                    _as_int(container["id"]) if container is not None else None
                )
                active = conn.execute(
                    "SELECT 1 FROM runs WHERE session_id = ? AND status IN ('queued','running') LIMIT 1",
                    (session["id"],),
                ).fetchone()
                if active:
                    result = master_focus.request_pending_focus(
                        conn,
                        master_session_id=session["id"],
                        container_id=resolved_container_id,
                        expected_version=payload["version"],
                    )
                else:
                    result = master_focus.change_focus(
                        conn,
                        master_session_id=session["id"],
                        container_id=resolved_container_id,
                        expected_version=payload["version"],
                    )
                conn.execute("COMMIT")
            except master_focus.MasterFocusError as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise _focus_http_error(exc) from exc
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        if result.get("changed"):
            app.state.hub.notify(session["id"])
        return {
            "focus": {
                key: result[key]
                for key in (
                    "current_epoch_id",
                    "current_container_id",
                    "pending_container_id",
                    "pending",
                    "version",
                )
            },
            "pending": bool(result["pending"]),
            "changed": bool(result.get("changed")),
        }

    def _graph_policy() -> dict[str, Any]:
        """Install-visible local-only Knowledge/Code extraction policy (Group 11)."""
        from ..graph_context import SEMANTIC_BACKEND_LOCAL

        egress = bool(app.state.config.get("graph_semantic_egress_enabled"))
        return {
            "semantic_egress_enabled": egress,
            "local_only": not egress,
            "semantic_backend_default": (
                "disabled" if egress else SEMANTIC_BACKEND_LOCAL
            ),
            "description": (
                "Knowledge and Code graphs use local structural extraction only. "
                "Cloud model egress stays off unless an explicit future captain "
                "policy enables it; configured cloud credentials never unlock it."
            ),
        }

    def _master_runner_id(profile: dict[str, Any]) -> Any:
        """The runner_id the settings contract reads back (F6): the stored
        master.runner_id that PUT writes, falling back to the identity profile's
        runner when unset (the derived default ensure_master_identity picked)."""
        return app_settings.get_setting(db(), "master.runner_id") or profile["runner_id"]

    @app.get("/api/settings/master")
    def get_master_settings(user: dict[str, Any] = Depends(current_user)):
        profile, _session = _identity(user)
        return {
            **app_settings.get_master_settings(db()),
            "runner_id": _master_runner_id(profile),
            "max_parallel": master_parallel_limit(app.state.config),
            "graph_policy": _graph_policy(),
        }

    @app.put("/api/settings/master")
    def put_master_settings(
        payload: dict[str, Any], user: dict[str, Any] = Depends(current_user)
    ):
        # Validate everything first, then write (S9): a 422 must have no side
        # effects, so the runner_id write moves below the budget validation.
        runner_id = payload.get("runner_id")
        if runner_id is not None:
            if not isinstance(runner_id, str) or not runner_is_selectable(runner_id):
                raise HTTPException(
                    status_code=422, detail="unknown Master backing runner"
                )
            _require_conforming_runner(runner_id)
        for boolean_key in ("unattended", "tour_core_done"):
            if boolean_key in payload and not isinstance(payload[boolean_key], bool):
                raise HTTPException(
                    status_code=422, detail=f"{boolean_key} must be true or false"
                )
        token_value: int | None | object = ...
        if "budget_tokens" in payload:
            token_value = (
                None
                if payload["budget_tokens"] in (None, "")
                else _as_int(payload["budget_tokens"])
            )
        try:
            settings = app_settings.set_master_settings(
                db(),
                unattended=bool(payload["unattended"])
                if "unattended" in payload
                else None,
                budget_turns=_as_int(payload["budget_turns"])
                if "budget_turns" in payload
                else None,
                budget_wall_seconds=_as_int(payload["budget_wall_seconds"])
                if "budget_wall_seconds" in payload
                else None,
                budget_tokens=token_value,
                tour_core_done=bool(payload["tour_core_done"])
                if "tour_core_done" in payload
                else None,
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if runner_id is not None:
            app_settings.set_setting(db(), "master.runner_id", runner_id)
        profile, _session = _identity(user)
        db().execute(
            "INSERT INTO audit_log(actor_user_id, action, target_type, target_id, metadata) "
            "VALUES (?, 'master.settings.change', 'settings', 'master', ?)",
            (
                user["id"],
                json.dumps(
                    {
                        key: value
                        for key, value in payload.items()
                        if key != "budget_tokens" or value is not None
                    }
                ),
            ),
        )
        return {
            **settings,
            "runner_id": _master_runner_id(profile),
            "max_parallel": master_parallel_limit(app.state.config),
            "graph_policy": _graph_policy(),
        }

    def _checkpoint_owned(checkpoint_id: int, user: dict[str, Any]):
        row = (
            db()
            .execute(
                "SELECT cp.* FROM job_checkpoints cp JOIN jobs j ON j.id = cp.job_id "
                "WHERE cp.id = ? AND (j.created_by = ? OR j.project_id IN (SELECT id FROM projects WHERE owner_user_id = ?))",
                (checkpoint_id, user["id"], user["id"]),
            )
            .fetchone()
        )
        if not row:
            raise HTTPException(status_code=404, detail="checkpoint not found")
        return row

    @app.get("/api/jobs/{job_id}/checkpoints")
    def get_job_checkpoints(job_id: int, user: dict[str, Any] = Depends(current_user)):
        job = (
            db()
            .execute(
                "SELECT id FROM jobs WHERE id = ? AND (created_by = ? OR project_id IN (SELECT id FROM projects WHERE owner_user_id = ?))",
                (job_id, user["id"], user["id"]),
            )
            .fetchone()
        )
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        return {"checkpoints": list_checkpoints(db(), job_id=job_id)}

    @app.get("/api/jobs/{job_id}/checkpoint/{checkpoint_id}/restore")
    def preview_checkpoint_restore(
        job_id: int, checkpoint_id: int, user: dict[str, Any] = Depends(current_user)
    ):
        row = _checkpoint_owned(checkpoint_id, user)
        if row["job_id"] != job_id:
            raise HTTPException(status_code=404, detail="checkpoint not found for job")
        try:
            return restore_impact(db(), checkpoint_id)
        except CheckpointError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/jobs/{job_id}/checkpoint/restore")
    def restore_job_checkpoint(
        job_id: int,
        payload: dict[str, Any],
        user: dict[str, Any] = Depends(current_user),
    ):
        checkpoint_id = _as_int(payload.get("checkpoint_id"))
        row = _checkpoint_owned(checkpoint_id, user)
        if row["job_id"] != job_id:
            raise HTTPException(status_code=404, detail="checkpoint not found for job")
        notify_sessions: set[int] = set()
        recovery_delivery: dict[str, Any] = {}

        def append_recovery(conn, recovery: dict[str, Any]) -> None:
            task_event = append_task_update(
                conn,
                job_id=job_id,
                mutation="checkpoint_restored",
                checkpoint_id=checkpoint_id,
            )
            notify_sessions.add(task_event["session_id"])
            recovery_intent = enqueue_master_recovery(
                conn,
                recovery=recovery,
                task_event_id=task_event["event_id"],
            )
            if recovery_intent is not None:
                recovery_delivery.update(recovery_intent)
            conn.execute(
                "INSERT INTO audit_log("
                "actor_user_id, action, target_type, target_id, metadata"
                ") VALUES (?, 'master.checkpoint.restore', 'job', ?, ?)",
                (
                    user["id"],
                    str(job_id),
                    json.dumps(
                        {
                            "checkpoint_id": checkpoint_id,
                            "actor": recovery["actor"],
                            "prior_status": recovery["prior_status"],
                            "restored_status": recovery["restored_status"],
                            "discarded_progress": recovery["discarded_progress"],
                            "conflicting_progress": recovery["conflicting_progress"],
                        },
                        ensure_ascii=False,
                    ),
                ),
            )

        try:
            with app.state.db_lock:
                result = restore_checkpoint(
                    db(),
                    checkpoint_id,
                    confirmed=payload.get("confirm") is True,
                    actor={"id": user["id"], "username": user["username"]},
                    on_restore=append_recovery,
                )
        except CheckpointError as exc:
            detail = str(exc)
            raise HTTPException(
                status_code=409 if "running" in detail else 422, detail=detail
            ) from exc
        for session_id in notify_sessions:
            app.state.hub.notify(session_id)
        projection = getattr(app.state, "master_projection", None)
        if recovery_delivery and projection is not None:
            projection.safe_process_recovery_outbox(_as_int(recovery_delivery["id"]))
        if recovery_delivery:
            repair = (
                db()
                .execute(
                    "SELECT state, failure_code FROM task_recovery_outbox WHERE id = ?",
                    (_as_int(recovery_delivery["id"]),),
                )
                .fetchone()
            )
            result["projection_repair"] = {
                "outbox_id": _as_int(recovery_delivery["id"]),
                "state": str(repair["state"]),
                "failure_code": repair["failure_code"],
            }
        else:
            result["projection_repair"] = None
        return result

    @app.put("/api/jobs/{job_id}/checkpoint/{checkpoint_id}/pin")
    def pin_job_checkpoint(
        job_id: int,
        checkpoint_id: int,
        payload: dict[str, Any],
        user: dict[str, Any] = Depends(current_user),
    ):
        row = _checkpoint_owned(checkpoint_id, user)
        if row["job_id"] != job_id:
            raise HTTPException(status_code=404, detail="checkpoint not found for job")
        db().execute(
            "UPDATE job_checkpoints SET pinned = ? WHERE id = ?",
            (1 if payload.get("pinned", True) else 0, checkpoint_id),
        )
        return checkpoint_payload(
            db()
            .execute("SELECT * FROM job_checkpoints WHERE id = ?", (checkpoint_id,))
            .fetchone()
        )

    def _message_journal(message_id: int, user: dict[str, Any]):
        row = (
            db()
            .execute(
                "SELECT m.id, s.id AS session_id, s.owner_user_id, s.mode, "
                "p.id AS project_id, p.path AS project_path "
                "FROM messages m JOIN sessions s ON s.id = m.session_id "
                "LEFT JOIN projects p ON p.id = s.project_id WHERE m.id = ?",
                (message_id,),
            )
            .fetchone()
        )
        if not row or row["owner_user_id"] != user["id"]:
            raise HTTPException(status_code=404, detail="message not found")
        if row["mode"] != "chat" or not row["project_path"]:
            raise HTTPException(
                status_code=409,
                detail="turn restore is available only for project Chat sessions",
            )
        return row

    @app.get("/api/chat/messages/{message_id}/restore-turn")
    def preview_turn_restore(
        message_id: int, user: dict[str, Any] = Depends(current_user)
    ):
        _message_journal(message_id, user)
        try:
            return turn_restore.preview(db(), message_id)
        except turn_restore.TurnRestoreError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/chat/messages/{message_id}/restore-turn")
    def restore_chat_turn(
        message_id: int,
        payload: dict[str, Any],
        user: dict[str, Any] = Depends(current_user),
    ):
        row = _message_journal(message_id, user)
        try:
            with container_registry.container_mutation_lock(
                db(),
                int(row["project_id"]),
            ):
                # Journal paths are literal (prune #138): container semantics
                # restore from the Container root, ops semantics from the Ops
                # root. Reroute-era rows were frozen to their historical
                # meaning by migration v60, so no name-based routing remains.
                result = turn_restore.restore(
                    db(),
                    message_id,
                    resolve_root=lambda semantics, rel: (
                        container_registry.ops_root(
                            db(),
                            int(row["project_id"]),
                        )
                        if semantics == turn_restore.ROOT_OPS_V1
                        else container_registry.container_root(
                            container_registry.get_container(
                                db(), int(row["project_id"])
                            )
                        )
                    ),
                    confirmed=payload.get("confirm") is True,
                    accept_active_master=payload.get("accept_active_master") is True,
                    accept_active_alpha=(
                        payload.get("accept_active_alpha")
                        if isinstance(payload.get("accept_active_alpha"), bool)
                        else None
                    ),
                )
                db().execute(
                    "INSERT INTO audit_log(actor_user_id, action, target_type, target_id, metadata) "
                    "VALUES (?, 'chat.turn.restore', 'message', ?, ?)",
                    (
                        user["id"],
                        str(message_id),
                        json.dumps({"paths": result["paths"]}),
                    ),
                )
        except turn_restore.TurnRestoreError as exc:
            detail = str(exc)
            raise HTTPException(
                status_code=409 if "Master" in detail or "active" in detail else 422,
                detail=detail,
            ) from exc
        return result

    def _attention_items(user: dict[str, Any]) -> list[dict[str, Any]]:
        """The live list: work that needs the owner *right now*.

        This is the Master desk's work panel and the source the Inbox ledger
        mirrors. The header popover reads the ledger instead (unread only), so
        an item the owner has already seen stops shouting - see
        ``notifications`` for the two-axis model.
        """

        def run_projection_for(job_id: Any) -> dict[str, Any] | None:
            try:
                normalized_job_id = _as_int(job_id)
            except (TypeError, ValueError):
                return None
            job = (
                db()
                .execute(
                    "SELECT id, status, created_at, started_at, finished_at, steps_state, "
                    "engine FROM jobs WHERE id = ?",
                    (normalized_job_id,),
                )
                .fetchone()
            )
            if not job:
                return None
            payload = dict(job)
            payload["steps_state"] = _json(payload.get("steps_state"), [])
            if job["engine"] == "graph":
                payload["node_states"] = [
                    dict(state)
                    for state in db()
                    .execute(
                        "SELECT status, started_at, finished_at FROM node_states "
                        "WHERE job_id = ? ORDER BY id",
                        (normalized_job_id,),
                    )
                    .fetchall()
                ]
            return canonical_job_payload(
                payload,
                connection=db(),
            )["run_projection"]

        items: list[dict[str, Any]] = []
        for row in (
            db()
            .execute(
                "SELECT * FROM attention_items WHERE status = 'open' ORDER BY created_at DESC, id DESC"
            )
            .fetchall()
        ):
            data = dict(row)
            attention_id = _as_int(data["id"])
            data["inline_ok"] = bool(data["inline_ok"])
            data["target"] = _json(data.pop("target_json"), {})
            data["actions"] = _json(data.pop("actions_json"), [])
            if data["kind"] == "master_decision":
                decision = (
                    db()
                    .execute(
                        "SELECT * FROM master_decisions "
                        "WHERE attention_item_id = ? AND owner_user_id = ?",
                        (attention_id, user["id"]),
                    )
                    .fetchone()
                )
                if decision is not None:
                    data["decision"] = master_decisions.decision_payload(db(), decision)
            data["id"] = f"attention:{attention_id}"
            items.append(data)
        for row in (
            db()
            .execute(
                "SELECT j.*, EXISTS(SELECT 1 FROM job_worktrees wt WHERE wt.job_id = j.id) AS has_worktree "
                "FROM jobs j WHERE j.status = 'review' AND (j.created_by = ? OR j.project_id IN "
                "(SELECT id FROM projects WHERE owner_user_id = ?)) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM master_decisions decision "
                "  WHERE decision.requesting_job_id = j.id "
                "  AND decision.state IN ('pending', 'deferred')"
                ") ORDER BY j.updated_at DESC",
                (user["id"], user["id"]),
            )
            .fetchall()
        ):
            steps = _json(row["steps_state"], [])
            final_simple = (
                bool(steps)
                and all(step.get("status") == "done" for step in steps)
                and not row["has_worktree"]
                and row["engine"] != "graph"
            )
            kind = "job_review" if final_simple else "job_diff"
            items.append(
                {
                    "id": f"job:{row['id']}",
                    "kind": kind,
                    "title": f"{row['title']} needs review",
                    "target": {
                        "view": "task",
                        "job_id": row["id"],
                        "engine": row["engine"],
                        "origin_master_session_id": row["origin_master_session_id"],
                    },
                    "inline_ok": final_simple,
                    "actions": ["approve", "reject"] if final_simple else [],
                    "status": "open",
                    "created_at": row["updated_at"],
                }
            )
        read_script = getattr(app.state, "master_read_node_script", None)
        if read_script:
            for row in (
                db()
                .execute(
                    "SELECT ns.node_id, j.id AS job_id, j.title, j.updated_at, j.origin_master_session_id FROM node_states ns "
                    "JOIN jobs j ON j.id = ns.job_id WHERE ns.status = 'failed' "
                    "AND ns.error LIKE 'script_approval_required:%' ORDER BY j.updated_at DESC"
                )
                .fetchall()
            ):
                try:
                    script = read_script(row["job_id"], row["node_id"], user)
                except HTTPException:
                    continue
                items.append(
                    {
                        "id": f"script:{row['job_id']}:{row['node_id']}",
                        "kind": "script_trust",
                        "title": f"Approve {script['script']} · sha256 {script['sha256']}",
                        "target": {
                            "view": "workflows",
                            "job_id": row["job_id"],
                            "engine": "graph",
                            "node_id": row["node_id"],
                            "sha256": script["sha256"],
                            "origin_master_session_id": row["origin_master_session_id"],
                        },
                        "inline_ok": True,
                        "actions": ["approve"],
                        "status": "open",
                        "created_at": row["updated_at"],
                    }
                )
        for row in (
            db()
            .execute(
                "SELECT si.*, j.title, j.engine, j.origin_master_session_id FROM satpam_interventions si JOIN jobs j ON j.id = si.job_id "
                "WHERE si.action = 'restart' AND si.status = 'pending' ORDER BY si.id DESC"
            )
            .fetchall()
        ):
            items.append(
                {
                    "id": f"satpam:{row['id']}",
                    "kind": "satpam_restart",
                    "title": f"Restart stuck work: {row['title']}",
                    "target": {
                        "view": "task",
                        "job_id": row["job_id"],
                        "engine": row["engine"],
                        "origin_master_session_id": row["origin_master_session_id"],
                    },
                    "inline_ok": True,
                    "actions": ["approve", "dismiss"],
                    "status": "open",
                    "created_at": row["created_at"],
                }
            )
        for item in items:
            target = item.get("target")
            if not isinstance(target, dict) or target.get("job_id") is None:
                continue
            projection = run_projection_for(target["job_id"])
            if projection is None:
                continue
            item["run_projection"] = projection
            if projection["status"] == "failed" and str(item.get("title", "")).endswith(
                " needs review"
            ):
                item["title"] = (
                    f"{str(item['title']).removesuffix(' needs review')} failed"
                )
        normalized_items = canonicalize_api_timestamps(items)
        normalized_items.sort(
            key=lambda item: str(item.get("created_at") or ""), reverse=True
        )
        return normalized_items

    def _refresh_ledger(user: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Settle stale items, mirror the live list, and return it by id."""
        notifications.settle(db())
        live = {item["id"]: item for item in _attention_items(user)}
        notifications.record(db(), live.values())
        return live

    def _ledger_payload(
        rows: list[dict[str, Any]], live: dict[str, dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Overlay the live state (fresh title, actions, projections) on history."""
        merged: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            current = live.get(item["id"])
            if current is not None:
                for key in (
                    "title",
                    "target",
                    "inline_ok",
                    "actions",
                    "run_projection",
                    "decision",
                ):
                    if key in current:
                        item[key] = current[key]
            merged.append(item)
        return canonicalize_api_timestamps(merged)

    @app.get("/api/attention")
    def get_attention(user: dict[str, Any] = Depends(current_user)):
        """Ephemeral header notifications: unread only, newest first."""
        live = _refresh_ledger(user)
        rows = notifications.list_items(db(), unread_only=True, limit=30)
        return {
            "items": _ledger_payload(rows, live),
            "count": notifications.unread_count(db()),
        }

    @app.get("/api/inbox")
    def get_inbox(
        unread: int = 0,
        limit: int = 60,
        before: int | None = None,
        user: dict[str, Any] = Depends(current_user),
    ):
        """The Inbox destination: every notification, read and unread."""
        live = _refresh_ledger(user)
        rows = notifications.list_items(
            db(),
            unread_only=bool(unread),
            limit=limit,
            before=before,
        )
        items = _ledger_payload(rows, live)
        # Compared against the *served* page size: a caller asking for 1000 gets
        # 200, and comparing to 1000 would report no next page and strand the
        # rest of the history.
        served = notifications.bounded_limit(limit)
        return {
            "items": items,
            "unread": notifications.unread_count(db()),
            "next_before": items[-1]["seq"] if len(items) >= served else None,
        }

    @app.post("/api/inbox/{item_id:path}/read")
    def set_inbox_read(
        item_id: str,
        payload: dict[str, Any] | None = None,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Mark one notification read or unread. The row itself never moves."""
        wanted = True if payload is None else bool(payload.get("read", True))
        if not notifications.set_read(db(), item_id, wanted):
            raise HTTPException(status_code=404, detail="notification not found")
        return {"ok": True, "id": item_id, "read": wanted}

    @app.post("/api/inbox/read-all")
    def read_all_inbox(user: dict[str, Any] = Depends(current_user)):
        """Clear the unread badge without discarding a single notification."""
        return {"ok": True, "read": notifications.mark_all_read(db())}

    @app.post("/api/inbox/client-error")
    def record_client_error(
        payload: dict[str, Any],
        user: dict[str, Any] = Depends(current_user),
    ):
        """Keep an error the owner saw in the browser after the toast is gone.

        The global error surface is ephemeral by design; this gives its
        diagnostic a durable home. Bounded and rate-limited server-side - the
        browser can file news, never work.
        """
        item_key = notifications.record_client_error(
            db(),
            key=str(payload.get("key") or ""),
            title=str(payload.get("title") or ""),
            detail=str(payload.get("detail") or ""),
            target=payload.get("target") if isinstance(payload.get("target"), dict) else None,
        )
        return {"ok": item_key is not None, "id": item_key}

    @app.post("/api/attention/{item_id:path}/dismiss")
    def dismiss_attention(
        item_id: str,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Acknowledge a header item (#157).

        Dismissing is *seen*: the row leaves the header and keeps its status,
        its actions and its place in the Inbox. For a pure notice - one with no
        decision behind it, listed in ``ACKNOWLEDGEABLE_KINDS`` - it is also
        *done*, so a Master budget notice does not linger on the Master desk
        after the owner has acknowledged it.
        """
        _refresh_ledger(user)
        if not notifications.acknowledge(db(), item_id):
            raise HTTPException(status_code=404, detail="attention item not found")
        return {"ok": True, "id": item_id}

    @app.get("/api/master/decisions/{decision_id}")
    def get_master_decision(
        decision_id: int,
        user: dict[str, Any] = Depends(current_user),
    ):
        try:
            row = master_decisions.get_decision(db(), decision_id, _as_int(user["id"]))
        except master_decisions.MasterDecisionError as exc:
            raise _decision_http_error(exc) from exc
        return master_decisions.decision_payload(db(), row)

    @app.post("/api/master/decisions/{decision_id}/defer")
    def defer_master_decision(
        decision_id: int,
        payload: dict[str, Any],
        user: dict[str, Any] = Depends(current_user),
    ):
        try:
            return master_decisions.defer_decision(
                db(),
                app,
                user,
                decision_id,
                _as_int(payload.get("expected_version")),
            )
        except master_decisions.MasterDecisionError as exc:
            raise _decision_http_error(exc) from exc

    @app.post("/api/master/decisions/{decision_id}/resolve")
    def resolve_master_decision(
        decision_id: int,
        payload: dict[str, Any],
        user: dict[str, Any] = Depends(current_user),
    ):
        try:
            return master_decisions.resolve_decision(
                db(),
                app,
                user,
                decision_id,
                _as_int(payload.get("expected_version")),
                payload.get("response"),
            )
        except master_decisions.MasterDecisionError as exc:
            raise _decision_http_error(exc) from exc

    def _acted(item_id: str, action: str) -> dict[str, Any]:
        # Acting on an item is the strongest possible "I have seen this", so it
        # leaves the ephemeral header even when the row lives on in the Inbox.
        notifications.set_read(db(), item_id, True)
        return {"ok": True, "id": item_id, "action": action}

    @app.post("/api/attention/{item_id:path}/act")
    def act_attention(
        item_id: str,
        payload: dict[str, Any],
        user: dict[str, Any] = Depends(current_user),
    ):
        action = str(payload.get("action") or "")
        if item_id.startswith("attention:"):
            attention_id = _as_int(item_id.split(":", 1)[1])
            row = (
                db()
                .execute(
                    "SELECT * FROM attention_items WHERE id = ? AND status = 'open'",
                    (attention_id,),
                )
                .fetchone()
            )
            if not row:
                raise HTTPException(status_code=404, detail="attention item not found")
            if not row["inline_ok"]:
                raise HTTPException(
                    status_code=400,
                    detail="this item must be handled on its linked surface",
                )
            target = _json(row["target_json"], {})
            if row["kind"] == "permission_job":
                options = target.get("options") or []
                wanted = "allow" if action == "approve" else "reject"
                option = next(
                    (o for o in options if str(o.get("kind", "")).startswith(wanted)),
                    None,
                )
                if not option or not app.state.worker.resolve_permission(
                    _as_int(target.get("run_id")),
                    str(target.get("request_id")),
                    str(option.get("optionId")),
                ):
                    raise HTTPException(
                        status_code=409, detail="permission request is no longer active"
                    )
            else:
                # Durable item kinds are navigation-only until an explicit,
                # server-owned mutation handler is mapped here.
                raise HTTPException(
                    status_code=400,
                    detail="this item must be handled on its linked surface",
                )
            db().execute(
                "UPDATE attention_items SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP WHERE id = ?",
                (attention_id,),
            )
            return _acted(item_id, action)
        if item_id.startswith("job:"):
            job_id = _as_int(item_id.split(":", 1)[1])
            current = next(
                (item for item in _attention_items(user) if item["id"] == item_id), None
            )
            if not current or not current["inline_ok"]:
                raise HTTPException(
                    status_code=400, detail="this review must be handled in Tasks"
                )
            approve_job = getattr(app.state, "master_approve_job", None)
            reject_job = getattr(app.state, "master_reject_job", None)
            if action == "approve" and approve_job:
                approve_job(job_id, None, user)
            elif action == "reject" and reject_job:
                reject_job(
                    job_id, JobRejectRequest(reason="Rejected from Attention"), user
                )
            elif action not in {"approve", "reject"}:
                raise HTTPException(status_code=400, detail="action is not available")
            else:
                raise HTTPException(
                    status_code=409, detail="job review service is unavailable"
                )
            return _acted(item_id, action)
        if item_id.startswith("script:"):
            parts = item_id.split(":", 2)
            if len(parts) != 3 or action != "approve":
                raise HTTPException(status_code=400, detail="action is not available")
            job_id, node_id = _as_int(parts[1]), parts[2]
            current = next(
                (item for item in _attention_items(user) if item["id"] == item_id), None
            )
            if not current or not current["inline_ok"]:
                raise HTTPException(
                    status_code=409, detail="script approval is no longer active"
                )
            approve_script = getattr(app.state, "master_approve_node_script", None)
            if not approve_script:
                raise HTTPException(
                    status_code=409, detail="script approval service is unavailable"
                )
            approve_script(
                job_id,
                node_id,
                GraphScriptApproveRequest(
                    expected_sha256=str(current["target"]["sha256"])
                ),
                user,
            )
            return _acted(item_id, action)
        if item_id.startswith("satpam:"):
            intervention_id = _as_int(item_id.split(":", 1)[1])
            row = (
                db()
                .execute(
                    "SELECT * FROM satpam_interventions WHERE id=? AND status='pending'",
                    (intervention_id,),
                )
                .fetchone()
            )
            if not row:
                raise HTTPException(status_code=404, detail="satpam item not found")
            if action == "approve":
                try:
                    app.state.worker.satpam.execute_restart(
                        row["job_id"], intervention_id
                    )
                except satpam.SatpamRestartError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
            elif action == "dismiss":
                db().execute(
                    "UPDATE satpam_interventions SET status='dismissed', resolved_at=CURRENT_TIMESTAMP WHERE id=?",
                    (intervention_id,),
                )
            else:
                raise HTTPException(status_code=400, detail="action is not available")
            return _acted(item_id, action)
        raise HTTPException(status_code=404, detail="attention item not found")
