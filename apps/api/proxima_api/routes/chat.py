"""Session / run / goal / message / event-stream / terminal routes for the Proxima API.

The chat runtime: sessions+messages, runs+goal loops, wiki-note draft/commit,
promote-to-workflow, dashboard, SSE event stream, the in-browser terminal WS, the
session event WS, and run get/cancel/permission. Extracted via register() —
handler bodies verbatim. user_from_token_query stays in main.py (shared) and is
passed via deps. No behavior change.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from ..artifacts import scan_project_artifacts, update_produced_artifacts
from .. import artifact_registry
from ..db import connect
from ..terminal import TerminalSession
from .. import fsapi
from .. import app_settings
from .. import auth_health as auth_health_mod
from .. import container_registry
from .. import design_scenes
from .. import file_targets
from .. import kinds
from .. import layout_map
from .. import scripts_library
from .. import state
from .. import image_providers
from .. import media_settings
from .. import video_providers
from .. import master_focus
from .. import wiki_memory
from .. import workflows as wf
from ..prompt_collaborations import collaboration_card_payload
from ..chat_collaboration import make_start_collaboration
from ..commands import agent_turn_for_command, skill_command_map
from ..capabilities import detect_for_runner, parse_selection
from ..run_state import active_run_clause, stale_params
from ..run_prompting import (
    append_vision_references,
    load_project_images,
    markdown_image_paths,
)
from ..runners import detect_runners
from ..goal_loop import GOAL_INSTRUCTIONS, build_goal_prompt
from ..schemas import (
    ChatSendRequest,
    GoalRequest,
    MessageCreateRequest,
    PermissionResponse,
    PromoteWorkflowRequest,
    RunCreateRequest,
    SessionCreateRequest,
    SessionUpdateRequest,
    WikiCommitRequest,
    WikiDraftRequest,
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


def _event_payload(row: sqlite3.Row) -> dict[str, Any]:
    event = dict(row)
    event["payload"] = _decode_json(event["payload"] or "{}")
    return event


def _sse_resume_cursor(after_id: int, last_event_id: str | None) -> int:
    """Resolve browser reconnect state without trusting an unbounded header."""
    sqlite_max_int = (1 << 63) - 1
    query_cursor = max(0, min(int(after_id), sqlite_max_int))
    try:
        header_cursor = int(str(last_event_id or "").strip())
    except (TypeError, ValueError, OverflowError):
        header_cursor = 0
    header_cursor = max(0, min(header_cursor, sqlite_max_int))
    return max(query_cursor, header_cursor)


async def _stream_session_events(
    app: Any,
    request: Request,
    session_id: int,
    after_id: int,
    db_factory: Callable[[], sqlite3.Connection],
) -> AsyncIterator[str]:
    hub = app.state.hub
    event_signal = hub.subscribe(session_id)
    last_id = after_id
    handshake_sent = False
    try:
        while not await request.is_disconnected():
            event_signal.clear()
            rows = (
                db_factory()
                .execute(
                    "SELECT * FROM events WHERE session_id = ? AND id > ? ORDER BY id ASC",
                    (session_id, last_id),
                )
                .fetchall()
            )
            for row in rows:
                last_id = row["id"]
                yield (
                    f"id: {row['id']}\nevent: {row['type']}\n"
                    f"data: {json.dumps(_event_payload(row))}\n\n"
                )
            if not handshake_sent:
                handshake_sent = True
                yield ": connected\n\n"
            try:
                await asyncio.wait_for(event_signal.wait(), timeout=15)
            except asyncio.TimeoutError as _exc:
                yield ": keepalive\n\n"
    finally:
        hub.unsubscribe(session_id, event_signal)


def register(app, deps):
    db = deps["db"]
    cfg = deps["cfg"]
    current_user = deps["current_user"]
    visible_project = deps["visible_project"]

    def _ops_output_links(
        conn: sqlite3.Connection,
        project_id: int | None,
        links: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        context = _artifact_target_context(conn, project_id)
        return _ops_output_links_in_context(conn, links, context)

    def _artifact_target_context(
        conn: sqlite3.Connection,
        project_id: int | None,
    ) -> file_targets.FileTargetContext | None:
        if not project_id:
            return None
        try:
            return file_targets.target_context(conn, project_id)
        except (
            container_registry.ContainerBoundaryError,
            file_targets.FileTargetError,
        ):
            return None

    def _ops_output_links_in_context(
        conn: sqlite3.Connection,
        links: list[dict[str, Any]],
        context: file_targets.FileTargetContext | None,
    ) -> list[dict[str, Any]]:
        if not links or context is None:
            return []
        project = {
            "id": context.project_id,
            "slug": context.project,
            "path": str(context.container_root),
        }
        try:
            return file_targets.add_artifact_targets(
                conn,
                project,
                links,
                context=context,
            )
        except (
            container_registry.ContainerBoundaryError,
            file_targets.FileTargetError,
        ):
            return []

    def _ops_output_link(
        conn: sqlite3.Connection,
        project_id: int | None,
        link: dict[str, Any],
    ) -> dict[str, Any]:
        context = _artifact_target_context(conn, project_id)
        if context is None:
            raise file_targets.FileTargetError(
                "artifact Area identity is unavailable"
            )
        project = {
            "id": context.project_id,
            "slug": context.project,
            "path": str(context.container_root),
        }
        try:
            return file_targets.add_artifact_target(
                conn,
                project,
                link,
                context=context,
            )
        except container_registry.ContainerBoundaryError as exc:
            raise file_targets.FileTargetError(str(exc)) from exc
    session_for_user = deps["session_for_user"]
    require_generic_run_mode = deps["require_generic_run_mode"]
    profile_for_user = deps["profile_for_user"]
    session_payload = deps["session_payload"]
    _project_root = deps["_project_root"]
    _ops_root = deps["_ops_root"]
    user_from_token_query = deps["user_from_token_query"]

    def _websocket_user(websocket: WebSocket, token: str) -> dict[str, Any] | None:
        """Apply the same revoked/expiry checks as HTTP and SSE auth."""
        try:
            return user_from_token_query(
                token or websocket.cookies.get("proxima_session", "")
            )
        except HTTPException:
            return None

    @app.get("/api/sessions")
    def list_sessions(user: dict[str, Any] = Depends(current_user)):
        # Main chat shows only the kinds the registry marks shown_in_main_chat
        # (kind is authoritative, never inferred from the title). A new session
        # mode = register it in kinds.py; this query needs no edit.
        modes = kinds.main_chat_modes()
        mode_placeholders = ",".join("?" for _ in modes)
        rows = (
            db()
            .execute(
                f"""
            SELECT s.*, p.slug AS project_slug, p.name AS project_name, pr.slug AS profile_slug, pr.name AS profile_name
            FROM sessions s
            LEFT JOIN projects p ON p.id = s.project_id
            LEFT JOIN profiles pr ON pr.id = s.profile_id
            WHERE s.owner_user_id = ?
              AND s.job_id IS NULL        -- workflow-job threads belong to Activity
              AND s.workflow_id IS NULL   -- workflow iterate/test chats are opened from Workflows
              AND IFNULL(s.mode, 'chat') IN ({mode_placeholders})
              AND EXISTS (SELECT 1 FROM messages m WHERE m.session_id = s.id)
            ORDER BY s.updated_at DESC, s.id DESC
            """,
                (user["id"], *modes),
            )
            .fetchall()
        )
        return {"sessions": [session_payload(dict(row)) for row in rows]}

    @app.get("/api/search")
    def search(q: str = "", user: dict[str, Any] = Depends(current_user)):
        term = q.strip()
        if len(term) < 2:
            return {"projects": [], "chats": [], "messages": []}
        like = (
            "%"
            + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            + "%"
        )
        uid = user["id"]
        search_modes = kinds.global_search_modes()
        mode_placeholders = ",".join("?" for _ in search_modes)
        projects = [
            dict(r)
            for r in db()
            .execute(
                "SELECT p.slug, p.name FROM projects p "
                "WHERE p.owner_user_id = ? AND (p.name LIKE ? ESCAPE '\\' OR p.slug LIKE ? ESCAPE '\\') ORDER BY p.name LIMIT 10",
                (uid, like, like),
            )
            .fetchall()
        ]
        # Include mode + project so the client can open design sessions in Studio
        # (they are excluded from GET /api/sessions) and switch project on click.
        chats = [
            dict(r)
            for r in db()
            .execute(
                "SELECT s.id, s.title, IFNULL(s.mode, 'chat') AS mode, "
                "p.slug AS project_slug, p.name AS project_name "
                "FROM sessions s LEFT JOIN projects p ON p.id = s.project_id "
                "WHERE s.owner_user_id = ? AND s.job_id IS NULL "
                "AND s.workflow_id IS NULL "
                f"AND IFNULL(s.mode, 'chat') IN ({mode_placeholders}) "
                "AND s.title LIKE ? ESCAPE '\\' "
                "ORDER BY s.updated_at DESC LIMIT 10",
                (uid, *search_modes, like),
            )
            .fetchall()
        ]
        msgs = [
            dict(r)
            for r in db()
            .execute(
                "SELECT m.session_id, m.role, substr(m.content, 1, 160) AS snippet, "
                "s.title AS session_title, IFNULL(s.mode, 'chat') AS mode, "
                "p.slug AS project_slug, p.name AS project_name "
                "FROM messages m JOIN sessions s ON s.id = m.session_id "
                "LEFT JOIN projects p ON p.id = s.project_id "
                "WHERE s.owner_user_id = ? "
                "AND s.job_id IS NULL AND s.workflow_id IS NULL "
                f"AND IFNULL(s.mode, 'chat') IN ({mode_placeholders}) "
                "AND m.content LIKE ? ESCAPE '\\' ORDER BY m.id DESC LIMIT 15",
                (uid, *search_modes, like),
            )
            .fetchall()
        ]
        return {"projects": projects, "chats": chats, "messages": msgs}

    @app.post("/api/sessions", status_code=201)
    def create_session(
        payload: SessionCreateRequest, user: dict[str, Any] = Depends(current_user)
    ):
        if payload.mode in {"master", "alpha"}:
            raise HTTPException(
                status_code=422, detail="Master sessions are created by the Master desk"
            )
        profile = profile_for_user(payload.profile_id, user)
        project_id = None
        if payload.project_slug:
            project = visible_project(payload.project_slug, user)
            project_id = project["id"]
        title = (payload.title or "New session").strip() or "New session"
        cur = db().execute(
            "INSERT INTO sessions(title, project_id, owner_user_id, profile_id, runner_id, visibility, mode) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                title,
                project_id,
                user["id"],
                profile["id"],
                profile["runner_id"],
                payload.visibility,
                payload.mode,
            ),
        )
        row = (
            db()
            .execute(
                """
            SELECT s.*, p.slug AS project_slug, p.name AS project_name, pr.slug AS profile_slug, pr.name AS profile_name
            FROM sessions s LEFT JOIN projects p ON p.id=s.project_id LEFT JOIN profiles pr ON pr.id=s.profile_id WHERE s.id=?
            """,
                (cur.lastrowid,),
            )
            .fetchone()
        )
        return session_payload(dict(row))

    @app.get("/api/sessions/{session_id}")
    def get_session(session_id: int, user: dict[str, Any] = Depends(current_user)):
        session_for_user(session_id, user)  # ownership / 404 check
        row = (
            db()
            .execute(
                """
            SELECT s.*, p.slug AS project_slug, p.name AS project_name, pr.slug AS profile_slug, pr.name AS profile_name
            FROM sessions s LEFT JOIN projects p ON p.id=s.project_id LEFT JOIN profiles pr ON pr.id=s.profile_id WHERE s.id=?
            """,
                (session_id,),
            )
            .fetchone()
        )
        return session_payload(dict(row))

    @app.patch("/api/sessions/{session_id}")
    def update_session(
        session_id: int,
        payload: SessionUpdateRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        session = session_for_user(session_id, user)
        if session["mode"] in {"master", "alpha"}:
            raise HTTPException(
                status_code=409,
                detail="the Master session is managed by the Master desk",
            )
        if session["owner_user_id"] != user["id"]:
            raise HTTPException(
                status_code=403, detail="only the session owner can change it"
            )
        if payload.title is not None and payload.title.strip():
            db().execute(
                "UPDATE sessions SET title = ?, manual_title = 1, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (payload.title.strip(), session_id),
            )
        if "project_slug" in payload.model_fields_set:
            # Adopt the chat into a project (slug, access-checked) or detach (null).
            project_id = (
                visible_project(payload.project_slug, user)["id"]
                if payload.project_slug
                else None
            )
            db().execute(
                "UPDATE sessions SET project_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (project_id, session_id),
            )
        if "profile_id" in payload.model_fields_set:
            # Persist the chat's agent (owned/valid via profile_for_user), keeping
            # runner_id in sync so the choice survives a reload.
            profile = profile_for_user(payload.profile_id, user)
            db().execute(
                "UPDATE sessions SET profile_id = ?, runner_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (profile["id"], profile["runner_id"], session_id),
            )
        row = (
            db()
            .execute(
                """
            SELECT s.*, p.slug AS project_slug, p.name AS project_name, pr.slug AS profile_slug, pr.name AS profile_name
            FROM sessions s LEFT JOIN projects p ON p.id=s.project_id LEFT JOIN profiles pr ON pr.id=s.profile_id WHERE s.id=?
            """,
                (session_id,),
            )
            .fetchone()
        )
        return session_payload(dict(row))

    @app.delete("/api/sessions/{session_id}")
    def delete_session(session_id: int, user: dict[str, Any] = Depends(current_user)):
        session = session_for_user(session_id, user)
        if session["mode"] in {"master", "alpha"}:
            raise HTTPException(
                status_code=409,
                detail="the Master session is managed by the Master desk",
            )
        if session["owner_user_id"] != user["id"]:
            raise HTTPException(
                status_code=403, detail="only the session owner can delete it"
            )
        if session[
            "job_id"
        ]:  # a job's thread — delete the job (keeps it from orphaning)
            raise HTTPException(
                status_code=400,
                detail="this thread belongs to a job; delete the job instead",
            )
        db().execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        return {"ok": True, "id": session_id}

    @app.get("/api/sessions/{session_id}/messages")
    def list_messages(session_id: int, user: dict[str, Any] = Depends(current_user)):
        session = session_for_user(session_id, user)
        rows = db().execute(
            "SELECT m.id, m.role, m.content, m.author, m.run_id, "
            "m.output_links, m.created_at, "
            "mc.focus_mode AS master_focus_mode, "
            "mc.focus_container_id AS master_focus_container_id, "
            "mc.target_mode AS master_target_mode, "
            "mc.target_container_id AS master_target_container_id, "
            "mc.target_area_id AS master_target_area_id, "
            "mf.message_id AS focus_message_id, "
            "mf.focus_epoch_id AS master_focus_epoch_id, "
            "COALESCE(mf.focus_container_id, mfe.container_id) "
            "AS message_focus_container_id, "
            "mf.subject_container_id AS message_subject_container_id "
            "FROM messages m LEFT JOIN master_message_context mc "
            "ON mc.message_id = m.id "
            "LEFT JOIN message_focus mf ON mf.message_id = m.id "
            "LEFT JOIN master_focus_epochs mfe ON mfe.id = mf.focus_epoch_id "
            "WHERE m.session_id = ? ORDER BY m.id ASC",
            (session_id,),
        ).fetchall()
        # Batch activity + duration for every assistant run in one pass each
        # (avoids an N+1: previously 2 queries per assistant message).
        run_ids = sorted(
            {
                _as_int(r["run_id"])
                for r in rows
                if r["role"] == "assistant" and r["run_id"]
            }
        )
        activity_by_run: dict[int, list[dict[str, Any]]] = {}
        duration_by_run: dict[int, int] = {}
        if run_ids:
            placeholders = ",".join("?" for _ in run_ids)
            order: dict[int, list[str]] = {}
            items: dict[int, dict[str, dict[str, Any]]] = {}
            for e in (
                db()
                .execute(
                    f"SELECT run_id, type, payload FROM events WHERE run_id IN ({placeholders}) "
                    "AND type IN ('tool.start','tool.complete') ORDER BY run_id, seq",
                    run_ids,
                )
                .fetchall()
            ):
                rid = e["run_id"]
                p = _decode_json(e["payload"] or "{}")
                tid = str(p.get("id") or "")
                if not tid:
                    continue
                order.setdefault(rid, [])
                items.setdefault(rid, {})
                if e["type"] == "tool.start":
                    if tid not in items[rid]:
                        order[rid].append(tid)
                    title = str(p.get("title") or "tool")
                    items[rid][tid] = {
                        "title": title,
                        "status": "running",
                        "subagent": title.strip().lower() == "task",
                    }
                elif tid in items[rid]:
                    items[rid][tid]["status"] = str(p.get("status") or "completed")
            for rid in order:
                activity_by_run[rid] = [items[rid][t] for t in order[rid]]
            for d in (
                db()
                .execute(
                    "SELECT id, (julianday(finished_at) - julianday(started_at)) * 86400 AS d "
                    f"FROM runs WHERE id IN ({placeholders}) AND started_at IS NOT NULL AND finished_at IS NOT NULL",
                    run_ids,
                )
                .fetchall()
            ):
                if d["d"] and d["d"] >= 1:
                    duration_by_run[d["id"]] = round(d["d"])
        journal_by_message = {
            item["message_id"]: item["path_count"]
            for item in db()
            .execute(
                "SELECT j.message_id, json_array_length(j.entries_json) AS path_count "
                "FROM turn_file_journals j WHERE j.session_id = ?",
                (session_id,),
            )
            .fetchall()
        }
        artifact_context = (
            _artifact_target_context(db(), session.get("project_id"))
            if any(
                row["output_links"] not in (None, "", "[]")
                for row in rows
            )
            else None
        )
        out = []
        for row in rows:
            m = dict(row)
            master_target_mode = m.pop("master_target_mode", None)
            master_focus_mode = m.pop("master_focus_mode", None)
            master_focus_container_id = m.pop("master_focus_container_id", None)
            master_target_container_id = m.pop("master_target_container_id", None)
            master_target_area_id = m.pop("master_target_area_id", None)
            focus_message_id = m.pop("focus_message_id", None)
            master_focus_epoch_id = m.pop("master_focus_epoch_id", None)
            message_focus_container_id = m.pop("message_focus_container_id", None)
            message_subject_container_id = m.pop("message_subject_container_id", None)
            if master_target_mode is not None and master_focus_mode is not None:
                m["master_target"] = {
                    "focus_mode": master_focus_mode,
                    "focus_container_id": master_focus_container_id,
                    "target_mode": master_target_mode,
                    "target_container_id": master_target_container_id,
                    "target_area_id": master_target_area_id,
                }
            if focus_message_id is not None:
                m["message_focus"] = {
                    "focus_epoch_id": master_focus_epoch_id,
                    "focus_container_id": message_focus_container_id,
                    "subject_container_id": message_subject_container_id,
                }
            try:
                links = _decode_json(m.pop("output_links", "[]") or "[]")
            except Exception:
                links = []
            if links:
                m["output_links"] = _ops_output_links_in_context(
                    db(),
                    links,
                    artifact_context,
                )
            if m.get("role") == "assistant" and m.get("run_id"):
                if m.get("id") in journal_by_message:
                    m["turn_restore"] = {
                        "available": True,
                        "paths_count": journal_by_message[m["id"]],
                    }
                act = activity_by_run.get(m["run_id"], [])
                # The interactive question-form isn't a tool call, so surface it as
                # a synthetic activity step so the panel reflects card creation too.
                if "<question-form" in (m.get("content") or ""):
                    act = act + [
                        {
                            "title": "Interactive form",
                            "status": "completed",
                            "subagent": False,
                        }
                    ]
                if act:
                    m["activity"] = act
                if m["run_id"] in duration_by_run:
                    m["duration_s"] = duration_by_run[m["run_id"]]
            out.append(m)
        g = (
            db()
            .execute(
                "SELECT goal_text, goal_status, goal_iteration, goal_max FROM sessions WHERE id = ?",
                (session_id,),
            )
            .fetchone()
        )
        goal = None
        if g and g["goal_text"] and g["goal_status"]:
            goal = {
                "objective": g["goal_text"],
                "status": g["goal_status"],
                "iteration": g["goal_iteration"],
                "max": g["goal_max"],
            }
        return {"messages": out, "goal": goal}

    @app.post("/api/sessions/{session_id}/messages")
    def create_message(
        session_id: int,
        payload: MessageCreateRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        session = session_for_user(session_id, user)
        if session["mode"] == "master":
            raise HTTPException(
                status_code=409, detail="Master messages must use /api/master/messages"
            )
        author = user["username"] if payload.role == "user" else None
        cur = db().execute(
            "INSERT INTO messages(session_id, role, content, author) VALUES (?, ?, ?, ?)",
            (session_id, payload.role, payload.content, author),
        )
        db().execute(
            "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (session_id,),
        )
        return {"id": cur.lastrowid, "role": payload.role, "content": payload.content}

    _start_prompt_collaboration = make_start_collaboration(app, db, profile_for_user)

    @app.post("/api/sessions/{session_id}/runs", status_code=202)
    def create_run(
        session_id: int,
        payload: RunCreateRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        session = session_for_user(session_id, user)
        require_generic_run_mode(session.get("mode"))
        # Each collaborator runs with THEIR OWN profile (not the session creator's),
        # so a shared-project member can work in any task/chat with their own agent.
        profile = profile_for_user(payload.profile_id, user)
        # Skill slash map for the active profile (enabled skills only). Cached
        # multi-root detection; MCP is never promoted to slash.
        skill_map: dict[str, str] = {}
        try:
            rid = profile.get("runner_id") or ""
            if rid:
                from ..runner_specs import runner_is_selectable, runner_spec

                if runner_is_selectable(rid):
                    spec = runner_spec(rid)
                    # Hermes source home comes from config (same as profiles route).
                    override = (
                        cfg.get("source_hermes_home") if rid == "hermes" else None
                    )
                    custom_roots = app_settings.get_custom_skill_roots(db())
                    detected = detect_for_runner(
                        spec,
                        override,
                        bundle_dir=cfg.get("bundled_skills_dir"),
                        custom_roots=custom_roots,
                    )
                    selection = parse_selection(profile.get("capabilities"))
                    skill_map = skill_command_map(
                        list(detected.get("skills") or []),
                        selection,
                    )
        except Exception:
            skill_map = {}
        agent_turn = agent_turn_for_command(payload.message, skill_map=skill_map)
        # A first-class method command owns its methodology. It runs as one agent
        # turn even if a collaboration chip was left selected in the composer.
        effective_prompt_mode = (
            "chat" if agent_turn is not None else payload.prompt_mode
        )
        if payload.instant_result is not None and not session.get("workflow_id"):
            raise HTTPException(
                status_code=400,
                detail="instant result is only available in workflow iteration sessions",
            )
        if payload.instant_result is not None and payload.prompt_mode != "chat":
            raise HTTPException(
                status_code=400,
                detail="prompt modes are only available for normal chat runs",
            )
        # No mode prefix in the stored user message: collaboration cards already
        # show their mode, while normal chat can carry a separate display label.
        display_message = payload.display_message or payload.message
        db().execute(
            "INSERT INTO messages(session_id, role, content, author) VALUES (?, 'user', ?, ?)",
            (session_id, display_message, user["username"]),
        )
        if effective_prompt_mode != "chat":
            return _start_prompt_collaboration(
                session, payload, user, profile, display_message
            )
        # Media prompts (/image and /design) short-circuit to the selected
        # generation provider — the ACP agent never sees them (left to improvise, it
        # builds a studio draft instead of generating). This is the endpoint the chat
        # UI actually posts to, so the interception must live here, not just in
        # /api/chat/send.
        if payload.instant_result is None:
            media = _maybe_complete_chat_media(session_id, payload, user)
            if media is not None:
                return media
        # Resume a goal that paused waiting for the user: their reply re-enters goal
        # mode (instructions appended so the loop continues from this turn). An
        # explicit method command starts its own methodology instead.
        prompt = agent_turn["message"] if agent_turn is not None else payload.message
        run_kind = (
            agent_turn["runKind"] if agent_turn is not None else effective_prompt_mode
        )
        goal = (
            db()
            .execute(
                "SELECT goal_text, goal_status FROM sessions WHERE id = ?",
                (session_id,),
            )
            .fetchone()
        )
        goal_superseded = False
        if agent_turn is not None:
            if goal and goal["goal_status"] == "blocked" and goal["goal_text"]:
                db().execute(
                    "UPDATE sessions SET goal_status = 'cancelled' WHERE id = ? AND goal_status = 'blocked'",
                    (session_id,),
                )
                goal_superseded = True
        elif goal and goal["goal_status"] == "blocked" and goal["goal_text"]:
            prompt = payload.message + GOAL_INSTRUCTIONS
            db().execute(
                "UPDATE sessions SET goal_status = 'running' WHERE id = ?",
                (session_id,),
            )
        if payload.instant_result is not None:
            cur = db().execute(
                """
                INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home, kind, started_at, heartbeat_at, finished_at)
                VALUES (?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                """,
                (
                    session_id,
                    session["project_id"],
                    user["id"],
                    profile["id"],
                    profile["runner_id"],
                    prompt,
                    payload.model or profile["default_model"],
                    profile["hermes_home"],
                    run_kind,
                ),
            )
            run_id = _as_int(cur.lastrowid)
            msg = db().execute(
                "INSERT INTO messages(session_id, role, content, author, run_id) VALUES (?, 'assistant', ?, ?, ?)",
                (session_id, payload.instant_result.strip(), profile["name"], run_id),
            )
            app.state.worker.add_event(
                run_id,
                session_id,
                session["project_id"],
                "run.queued",
                {
                    "runner": profile["runner_id"],
                    "label": display_message,
                    "prompt_mode": effective_prompt_mode,
                },
            )
            if goal_superseded:
                app.state.worker.add_event(
                    run_id,
                    session_id,
                    session["project_id"],
                    "goal.update",
                    {"status": "cancelled"},
                )
            app.state.worker.add_event(
                run_id, session_id, session["project_id"], "run.started", {}
            )
            app.state.worker.add_event(
                run_id,
                session_id,
                session["project_id"],
                "message.complete",
                {
                    "message_id": msg.lastrowid,
                    "text": payload.instant_result.strip(),
                    "output_links": [],
                },
            )
            app.state.worker.add_event(
                run_id,
                session_id,
                session["project_id"],
                "run.completed",
                {"stop_reason": "instant"},
            )
            db().execute(
                "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (session_id,),
            )
            return {"run_id": run_id, "session_id": session_id, "status": "completed"}
        cur = db().execute(
            """
            INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home, kind)
            VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (
                session_id,
                session["project_id"],
                user["id"],
                profile["id"],
                profile["runner_id"],
                prompt,
                payload.model or profile["default_model"],
                profile["hermes_home"],
                run_kind,
            ),
        )
        run_id = _as_int(cur.lastrowid)
        app.state.worker.add_event(
            run_id,
            session_id,
            session["project_id"],
            "run.queued",
            {
                "runner": profile["runner_id"],
                "label": display_message,
                "prompt_mode": effective_prompt_mode,
            },
        )
        if goal_superseded:
            app.state.worker.add_event(
                run_id,
                session_id,
                session["project_id"],
                "goal.update",
                {"status": "cancelled"},
            )
        db().execute(
            "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (session_id,),
        )
        return {"run_id": run_id, "session_id": session_id, "status": "queued"}

    @app.post("/api/sessions/{session_id}/goal", status_code=202)
    def start_goal(
        session_id: int,
        payload: GoalRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        session = session_for_user(session_id, user)
        require_generic_run_mode(session.get("mode"))
        profile = profile_for_user(payload.profile_id, user)
        db().execute(
            "UPDATE sessions SET goal_text = ?, goal_status = 'running', goal_iteration = 0, goal_max = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (payload.objective, payload.max_iter, session_id),
        )
        db().execute(
            "INSERT INTO messages(session_id, role, content, author) VALUES (?, 'user', ?, ?)",
            (session_id, f"🎯 Goal: {payload.objective}", user["username"]),
        )
        cur = db().execute(
            "INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?)",
            (
                session_id,
                session["project_id"],
                user["id"],
                profile["id"],
                profile["runner_id"],
                build_goal_prompt(payload.objective, True),
                payload.model or profile["default_model"],
                profile["hermes_home"],
            ),
        )
        run_id = _as_int(cur.lastrowid)
        app.state.worker.add_event(
            run_id,
            session_id,
            session["project_id"],
            "goal.update",
            {
                "status": "running",
                "iteration": 0,
                "max": payload.max_iter,
                "objective": payload.objective,
            },
        )
        app.state.worker.add_event(
            run_id,
            session_id,
            session["project_id"],
            "run.queued",
            {"runner": profile["runner_id"], "goal": True},
        )
        return {"run_id": run_id, "session_id": session_id, "status": "running"}

    @app.post("/api/sessions/{session_id}/goal/cancel")
    def cancel_goal(session_id: int, user: dict[str, Any] = Depends(current_user)):
        session = session_for_user(session_id, user)
        db().execute(
            "UPDATE sessions SET goal_status = 'cancelled' WHERE id = ? AND goal_status = 'running'",
            (session_id,),
        )
        active = (
            db()
            .execute(
                "SELECT id, project_id FROM runs WHERE session_id = ? AND status IN ('queued','running') ORDER BY id DESC",
                (session_id,),
            )
            .fetchall()
        )
        if active:
            # Mark the run cancelled BEFORE signalling the agent, so the worker's
            # post-prompt guard sees 'cancelled' and doesn't save the interrupted
            # turn as completed. A still-queued continuation is cancelled too, so
            # claim_run won't execute one more goal turn after the user cancelled.
            db().execute(
                "UPDATE runs SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP WHERE session_id = ? AND status IN ('queued','running')",
                (session_id,),
            )
            for r in active:
                app.state.worker.add_event(
                    _as_int(r["id"]), session_id, r["project_id"], "run.cancelled", {}
                )
                app.state.worker.cancel(_as_int(r["id"]))
            if session["mode"] == "master":
                with app.state.db_lock:
                    changed_focus = master_focus.apply_pending_if_idle(
                        db(),
                        master_session_id=session_id,
                    )
                if changed_focus:
                    app.state.hub.notify(session_id)
        lr = (
            db()
            .execute(
                "SELECT id FROM runs WHERE session_id = ? ORDER BY id DESC LIMIT 1",
                (session_id,),
            )
            .fetchone()
        )
        if lr:
            app.state.worker.add_event(
                _as_int(lr["id"]),
                session_id,
                session["project_id"],
                "goal.update",
                {"status": "cancelled"},
            )
        return {"status": "cancelled"}

    def _session_wiki_root(
        session: dict[str, Any], user: dict[str, Any]
    ) -> Path | None:
        """The session's project wiki, resolved through the per-project layout
        map (prune C4) - e.g. a '.' project's root wiki/. Wiki is
        project-scoped — a project-less chat has no wiki target."""
        if not session["project_id"]:
            return None
        prow = (
            db()
            .execute("SELECT slug FROM projects WHERE id = ?", (session["project_id"],))
            .fetchone()
        )
        if not prow:
            return None
        project = visible_project(prow["slug"], user)
        try:
            return layout_map.project_layout(db(), project).dir("wiki")
        except container_registry.ContainerBoundaryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/sessions/{session_id}/wiki-note/draft", status_code=202)
    def wiki_note_draft(
        session_id: int,
        payload: WikiDraftRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        session = session_for_user(session_id, user)
        require_generic_run_mode(session.get("mode"))
        wiki_root = _session_wiki_root(session, user)
        if wiki_root is None:
            raise HTTPException(
                status_code=400,
                detail="This chat has no project, so there is no wiki to save to.",
            )
        profile = profile_for_user(payload.profile_id, user)
        notes = fsapi.walk_files(wiki_root) if Path(wiki_root).is_dir() else []
        prompt = wiki_memory.build_draft_prompt(notes)
        cur = db().execute(
            """
            INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home, kind)
            VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, 'wiki_draft')
            """,
            (
                session_id,
                session["project_id"],
                user["id"],
                profile["id"],
                profile["runner_id"],
                prompt,
                profile["default_model"],
                profile["hermes_home"],
            ),
        )
        run_id = _as_int(cur.lastrowid)
        app.state.worker.add_event(
            run_id,
            session_id,
            session["project_id"],
            "run.queued",
            {"runner": profile["runner_id"], "kind": "wiki_draft"},
        )
        return {"run_id": run_id, "session_id": session_id, "status": "queued"}

    @app.post("/api/sessions/{session_id}/promote-workflow", status_code=202)
    def promote_workflow(
        session_id: int,
        payload: PromoteWorkflowRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        session = session_for_user(session_id, user)
        require_generic_run_mode(session.get("mode"))
        profile = profile_for_user(payload.profile_id, user)
        rows = (
            db()
            .execute(
                "SELECT role, content FROM messages WHERE session_id = ? ORDER BY id DESC LIMIT 50",
                (session_id,),
            )
            .fetchall()
        )
        convo = "\n".join(f"{m['role']}: {m['content']}" for m in reversed(rows))
        graph_planning = payload.engine in ("graph", "auto")
        # Per-job targets (T1/T2): the slicer binds each job to a real container
        # area, so it must be told which ones exist. No project ⇒ no code areas
        # ⇒ every job targets ops.
        code_areas: list[str] = []
        # The script library catalog (T6): the slicer may emit deterministic
        # script jobs, but only for scripts that actually exist — so it is told
        # exactly what the library holds (empty ⇒ agent jobs only).
        scripts_catalog: list[dict[str, str]] = []
        if graph_planning and session["project_id"]:
            code_areas = [
                r["rel_path"]
                for r in db()
                .execute(
                    "SELECT rel_path FROM project_areas WHERE project_id = ? "
                    "AND kind = 'code' AND source != 'excluded' ORDER BY rel_path",
                    (session["project_id"],),
                )
                .fetchall()
            ]
            prow = (
                db()
                .execute(
                    "SELECT id, path, path_identity FROM projects WHERE id = ?",
                    (session["project_id"],),
                )
                .fetchone()
            )
            if prow and prow["path"]:
                # The script library folder is per-project (layout map, C4).
                scripts_catalog = scripts_library.scan_catalog(
                    layout_map.project_layout(db(), prow).dir("scripts")
                )
        prompt = (
            wf.architect_system(
                graph=graph_planning, code_areas=code_areas, scripts=scripts_catalog
            )
            + "\n\nCONVERSATION:\n"
            + convo
        )
        run_kind = "workflow_graph_draft" if graph_planning else "workflow_draft"
        cur = db().execute(
            """
            INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home, kind)
            VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?)
            """,
            (
                session_id,
                session["project_id"],
                user["id"],
                profile["id"],
                profile["runner_id"],
                prompt,
                profile["default_model"],
                profile["hermes_home"],
                run_kind,
            ),
        )
        run_id = _as_int(cur.lastrowid)
        app.state.worker.add_event(
            run_id,
            session_id,
            session["project_id"],
            "run.queued",
            {"runner": profile["runner_id"], "kind": run_kind},
        )
        return {"run_id": run_id, "session_id": session_id, "status": "queued"}

    @app.post("/api/sessions/{session_id}/wiki-note/commit")
    def wiki_note_commit(
        session_id: int,
        payload: WikiCommitRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        session = session_for_user(session_id, user)
        mutation = (
            container_registry.container_mutation_lock(db(), int(session["project_id"]))
            if session.get("project_id")
            else contextlib.nullcontext()
        )
        with mutation:
            root = _session_wiki_root(session, user)
            if root is None:
                raise HTTPException(status_code=400, detail="no wiki for this session")
            try:
                if payload.mode == "append":
                    try:
                        prior = fsapi.read_file(root, payload.path)
                    except fsapi.FsError as _exc:
                        prior = ""
                    content = (
                        (prior.rstrip() + "\n\n" + payload.content.strip() + "\n")
                        if prior
                        else payload.content
                    )
                else:
                    content = payload.content
                fsapi.write_file(root, payload.path, content)
            except fsapi.FsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            db().execute(
                "INSERT INTO audit_log(actor_user_id, action, target_type, target_id, metadata) VALUES (?, 'wiki.note.commit', 'wiki', ?, ?)",
                (
                    user["id"],
                    payload.path,
                    json.dumps({"mode": payload.mode, "session_id": session_id}),
                ),
            )
            # Automatic index regeneration follows the project's own detected
            # wiki location (adaptive memory writes, prune C5); the seam
            # returns None when the per-project toggle is off.
            try:
                memory_root = layout_map.wiki_memory_write_root(
                    db(), int(session["project_id"])
                )
                if memory_root is not None and memory_root == Path(root):
                    wiki_memory.rebuild_index(memory_root)
            except Exception:
                logging.getLogger("proxima.api").exception(
                    "wiki index rebuild failed (non-fatal)"
                )
        return {"ok": True, "path": payload.path}

    def _chat_media_kind(message: str) -> tuple[str, str] | None:
        """Command-only by owner decision: generation costs credits, so only an
        explicit /image, /gambar, /video, /klip, or /design command triggers it."""
        text = (message or "").strip()
        low = text.lower()
        command = low.split(maxsplit=1)[0] if low else ""
        arg = text[len(command) :].strip()
        if command in {"/design", "/image-studio", "/design-studio"}:
            return "image-studio", arg or "Create a Design Studio draft."
        if command in {"/image", "/gambar"}:
            return "image", arg or "Generate an image."
        if command in {"/video", "/klip"}:
            return "video", arg or "Generate a video."
        return None

    def _project_slug_for_session(session: sqlite3.Row | dict[str, Any]) -> str | None:
        project_id = session["project_id"] if "project_id" in session.keys() else None
        if not project_id:
            return None
        row = (
            db()
            .execute("SELECT slug FROM projects WHERE id = ?", (project_id,))
            .fetchone()
        )
        return row["slug"] if row else None

    def _merge_session_artifact(
        conn: sqlite3.Connection, session_id: int, artifact: dict[str, Any]
    ) -> None:
        def _merge(current: list[Any]) -> list[Any]:
            merged = {
                (a.get("type"), a.get("path")): a
                for a in current
                if isinstance(a, dict)
            }
            merged[(artifact.get("type"), artifact.get("path"))] = artifact
            return list(merged.values())

        update_produced_artifacts(conn, session_id, _merge)

    def _resolve_chat_image_gen() -> dict[str, Any]:
        cfg = app_settings.get_json(db(), app_settings.IMAGE_GEN_KEY)
        if (
            not isinstance(cfg, dict)
            or cfg.get("provider") not in image_providers.PROVIDERS
        ):
            return {
                "provider": image_providers.DEFAULT_PROVIDER,
                "baseUrl": None,
                "model": None,
                "apiKey": None,
            }
        return cfg

    def _save_chat_media(
        slug: str,
        user: dict[str, Any],
        run_id: int,
        *,
        subdir: str,
        extension: str,
        data: bytes,
    ) -> tuple[Path, str]:
        """Write generated media into the project's mapped artifacts folder.

        The save location follows the layout map and the returned record path is
        the same container-relative path (#139). Shared by every chat media kind
        so image and video cannot drift on where deliverables land.
        """
        project = visible_project(slug, user)
        with container_registry.container_mutation_lock(db(), project):
            layout = layout_map.project_layout(db(), project)
            media_rel = f"{layout.rel_paths['artifacts']}/media/{subdir}"
            stamp = _as_int(time.time())
            target = fsapi.resolve_in_project(
                layout.container_root,
                f"{media_rel}/chat-{stamp}-{run_id}{extension}",
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            i = 1
            while target.exists():
                target = target.parent / f"chat-{stamp}-{run_id}-{i}{extension}"
                i += 1
            target.write_bytes(data)
            return target, target.relative_to(layout.container_root).as_posix()

    def _complete_media_run(session: sqlite3.Row | dict[str, Any], payload: ChatSendRequest | RunCreateRequest, user: dict[str, Any], kind: str, artifact: dict[str, Any], text: str) -> dict[str, Any]:
        try:
            artifact = _ops_output_link(
                db(),
                session["project_id"],
                artifact,
            )
        except file_targets.FileTargetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        profile = profile_for_user(payload.profile_id, user)
        cur = db().execute(
            """
            INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home, kind, started_at, heartbeat_at, finished_at)
            VALUES (?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            (
                session["id"],
                session["project_id"],
                user["id"],
                profile["id"],
                profile["runner_id"],
                payload.message,
                payload.model or profile["default_model"],
                profile["hermes_home"],
                f"media_{kind}",
            ),
        )
        run_id = _as_int(cur.lastrowid)
        msg = db().execute(
            "INSERT INTO messages(session_id, role, content, author, run_id, output_links) VALUES (?, 'assistant', ?, ?, ?, ?)",
            (session["id"], text, profile["name"], run_id, json.dumps([artifact])),
        )
        _merge_session_artifact(db(), session["id"], artifact)
        # Same durable registry feed as agent runs (Archive list/type filters).
        try:
            artifact_registry.record_run_outputs(
                db(), run_id, session["id"], session["project_id"], [artifact]
            )
        except Exception:
            logging.getLogger("proxima.api").exception(
                "media artifact registry feed failed (non-fatal)"
            )
        app.state.worker.add_event(
            run_id,
            session["id"],
            session["project_id"],
            "run.queued",
            {"runner": profile["runner_id"], "kind": f"media_{kind}"},
        )
        app.state.worker.add_event(
            run_id, session["id"], session["project_id"], "run.started", {}
        )
        app.state.worker.add_event(
            run_id,
            session["id"],
            session["project_id"],
            "message.complete",
            {"message_id": msg.lastrowid, "text": text, "output_links": [artifact]},
        )
        app.state.worker.add_event(
            run_id,
            session["id"],
            session["project_id"],
            "run.completed",
            {"stop_reason": "media"},
        )
        db().execute(
            "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (session["id"],),
        )
        return {
            "run_id": run_id,
            "session_id": session["id"],
            "status": "completed",
            "media_action": kind,
            "artifact": artifact,
        }

    def _complete_media_ask(
        session: sqlite3.Row | dict[str, Any],
        payload: ChatSendRequest | RunCreateRequest,
        user: dict[str, Any],
        kind: str,
        text: str,
    ) -> dict[str, Any]:
        """Post a form-only assistant turn (a <question-form>, no artifact, nothing
        generated) — used when a /image or /design brief is too thin to act on. The
        form's ``submit-as`` re-issues the command with the answers, so the SAME media
        path fires again with an enriched brief. Mirrors _complete_media_run's events
        so the chat renders it like any finished turn, just without output links."""
        profile = profile_for_user(payload.profile_id, user)
        cur = db().execute(
            """
            INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home, kind, started_at, heartbeat_at, finished_at)
            VALUES (?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            (
                session["id"],
                session["project_id"],
                user["id"],
                profile["id"],
                profile["runner_id"],
                payload.message,
                payload.model or profile["default_model"],
                profile["hermes_home"],
                f"media_ask_{kind}",
            ),
        )
        run_id = _as_int(cur.lastrowid)
        msg = db().execute(
            "INSERT INTO messages(session_id, role, content, author, run_id) VALUES (?, 'assistant', ?, ?, ?)",
            (session["id"], text, profile["name"], run_id),
        )
        app.state.worker.add_event(
            run_id,
            session["id"],
            session["project_id"],
            "run.queued",
            {"runner": profile["runner_id"], "kind": f"media_ask_{kind}"},
        )
        app.state.worker.add_event(
            run_id, session["id"], session["project_id"], "run.started", {}
        )
        app.state.worker.add_event(
            run_id,
            session["id"],
            session["project_id"],
            "message.complete",
            {"message_id": msg.lastrowid, "text": text, "output_links": []},
        )
        app.state.worker.add_event(
            run_id,
            session["id"],
            session["project_id"],
            "run.completed",
            {"stop_reason": "media"},
        )
        db().execute(
            "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (session["id"],),
        )
        return {
            "run_id": run_id,
            "session_id": session["id"],
            "status": "completed",
            "media_action": f"{kind}_ask",
        }

    # Compact clarifying forms shown when a /image or /design brief is too thin to act
    # on. `submit-as` makes answering re-issue the command with the answers as the brief.
    _MEDIA_BRIEF_FORMS = {
        "image": (
            "Before I generate — a couple of quick things so it lands right:\n"
            '<question-form id="image-brief" title="What should I make?" submit-as="/image">\n'
            '{"questions":[\n'
            '  {"id":"subject","label":"What should the image show?","type":"text","required":true,"placeholder":"e.g. an orange cat asleep on a sofa"},\n'
            '  {"id":"style","label":"Style / mood","type":"text","placeholder":"e.g. photographic, cinematic, flat illustration"},\n'
            '  {"id":"aspect","label":"Size / aspect","type":"radio","options":[{"value":"square 1:1","label":"Square 1:1"},{"value":"portrait 4:5","label":"Portrait 4:5"},{"value":"story 9:16","label":"Story 9:16"},{"value":"landscape 16:9","label":"Landscape 16:9"}]}\n'
            "]}\n"
            "</question-form>"
        ),
        "video": (
            "Before I generate - a couple of quick things so the clip lands right:\n"
            '<question-form id="video-brief" title="What should the video show?" submit-as="/video">\n'
            '{"questions":[\n'
            '  {"id":"subject","label":"What happens in the clip?","type":"text","required":true,"placeholder":"e.g. an orange cat stretching on a sunlit sofa"},\n'
            '  {"id":"style","label":"Style / mood","type":"text","placeholder":"e.g. cinematic, handheld documentary, 3D animation"},\n'
            '  {"id":"aspect","label":"Format","type":"radio","options":[{"value":"landscape 16:9","label":"Landscape 16:9"},{"value":"vertical 9:16","label":"Vertical 9:16"},{"value":"square 1:1","label":"Square 1:1"}]}\n'
            "]}\n"
            "</question-form>"
        ),
        "image-studio": (
            "Before I draft the design — a few quick things so it's on-brief:\n"
            '<question-form id="design-brief" title="What are we designing?" submit-as="/design">\n'
            '{"questions":[\n'
            '  {"id":"goal","label":"Main message / goal?","type":"text","required":true,"placeholder":"e.g. promo 20% off the new coffee menu"},\n'
            '  {"id":"format","label":"Format","type":"radio","options":[{"value":"IG post 1:1","label":"IG post 1:1"},{"value":"IG story 9:16","label":"IG story 9:16"},{"value":"poster","label":"Poster"},{"value":"web banner","label":"Web / banner"}]},\n'
            '  {"id":"audience","label":"Who is it for?","type":"text","placeholder":"e.g. young adults 18–25"},\n'
            '  {"id":"mood","label":"Visual mood / style","type":"text","placeholder":"e.g. clean minimal, bold energetic"},\n'
            '  {"id":"copy","label":"Specific headline/copy? (optional)","type":"text","placeholder":"leave blank to let me write it"}\n'
            "]}\n"
            "</question-form>"
        ),
    }

    def _media_brief_is_thin(message: str) -> bool:
        """A brief is 'thin' when the user gave (almost) no direction: no attached
        reference image and fewer than 3 words after the command. Answers submitted
        back from the form are long, so they never re-trigger the ask."""
        text = (message or "").strip()
        command = text.lower().split(maxsplit=1)[0] if text else ""
        arg = text[len(command) :].strip()
        if re.search(r"!\[[^\]]*\]\([^)]+\)", arg):
            return False  # has an attached image — intent is clear enough
        words = [
            w for w in re.split(r"\s+", re.sub(r"!\[[^\]]*\]\([^)]+\)", "", arg)) if w
        ]
        return len(words) < 3

    MEDIA_RUN_MAX_SECONDS = 1800.0

    def _finish_media_run(
        run_id: int,
        session_id: int,
        project_id: int | None,
        profile_name: str,
        generate_fn,
        database_path: str,
    ) -> None:
        """Background completion of a media run: heartbeats while the provider works
        (keeps the stale-run reaper away), then lands the result — or the error — as
        an assistant message + run events, exactly like an agent run finishing."""
        worker = app.state.worker
        conn = connect(database_path)
        generation_thread: threading.Thread | None = None
        try:
            done = threading.Event()
            box: dict[str, Any] = {}

            def work() -> None:
                try:
                    box["result"] = generate_fn(run_id)
                except (
                    Exception
                ) as exc:  # provider errors surface in-thread, in the chat
                    box["error"] = exc
                finally:
                    done.set()

            generation_thread = threading.Thread(
                target=work,
                daemon=True,
                name=f"media-run-{run_id}-gen",
            )
            generation_thread.start()
            started = time.monotonic()
            while not done.wait(20.0):
                if time.monotonic() - started > MEDIA_RUN_MAX_SECONDS:
                    box.setdefault(
                        "error",
                        TimeoutError(
                            f"Media generation timed out after {_as_int(MEDIA_RUN_MAX_SECONDS)}s."
                        ),
                    )
                    break
                with app.state.db_lock:
                    heartbeat = conn.execute(
                        "UPDATE runs SET heartbeat_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'",
                        (run_id,),
                    )
                if heartbeat.rowcount != 1:
                    return
            error = box.get("error")
            if error is not None:
                detail = str(error) or error.__class__.__name__
                text = f"⚠️ Media generation failed: {detail}"
                with app.state.db_lock:
                    updated = conn.execute(
                        "UPDATE runs SET status = 'failed', finished_at = CURRENT_TIMESTAMP "
                        "WHERE id = ? AND status = 'running'",
                        (run_id,),
                    )
                    if updated.rowcount != 1:
                        return
                    msg = conn.execute(
                        "INSERT INTO messages(session_id, role, content, author, run_id) VALUES (?, 'assistant', ?, ?, ?)",
                        (session_id, text, profile_name, run_id),
                    )
                    conn.execute(
                        "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (session_id,),
                    )
                worker.add_event(
                    run_id,
                    session_id,
                    project_id,
                    "message.complete",
                    {"message_id": msg.lastrowid, "text": text, "output_links": []},
                )
                worker.add_event(
                    run_id, session_id, project_id, "run.failed", {"error": detail}
                )
                run_row = conn.execute(
                    "SELECT * FROM runs WHERE id = ?", (run_id,)
                ).fetchone()
                if run_row:
                    worker._advance_job(dict(run_row), f"BLOCKED: {text}")
                return
            artifact, text = box["result"]
            artifact = _ops_output_link(conn, project_id, artifact)
            with app.state.db_lock:
                updated = conn.execute(
                    "UPDATE runs SET status = 'completed', finished_at = CURRENT_TIMESTAMP, heartbeat_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND status = 'running'",
                    (run_id,),
                )
                if updated.rowcount != 1:
                    return
                msg = conn.execute(
                    "INSERT INTO messages(session_id, role, content, author, run_id, output_links) VALUES (?, 'assistant', ?, ?, ?, ?)",
                    (session_id, text, profile_name, run_id, json.dumps([artifact])),
                )
                _merge_session_artifact(conn, session_id, artifact)
                # Chat /image (and other async media) must land in Archive too -
                # agent runs already feed the registry via RunOutputs; media was missing.
                try:
                    artifact_registry.record_run_outputs(
                        conn, run_id, session_id, project_id, [artifact]
                    )
                except Exception:
                    logging.getLogger("proxima.api").exception(
                        "media artifact registry feed failed (non-fatal)"
                    )
                conn.execute(
                    "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (session_id,),
                )
            worker.add_event(
                run_id,
                session_id,
                project_id,
                "message.complete",
                {"message_id": msg.lastrowid, "text": text, "output_links": [artifact]},
            )
            worker.add_event(
                run_id,
                session_id,
                project_id,
                "run.completed",
                {"stop_reason": "media"},
            )
            run_row = conn.execute(
                "SELECT * FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if run_row:
                worker._advance_job(dict(run_row), text)
        except Exception:
            logging.getLogger("proxima.api").exception(
                "media run %s finalization failed", run_id
            )
            with contextlib.suppress(Exception):
                with app.state.db_lock:
                    updated = conn.execute(
                        "UPDATE runs SET status = 'failed', finished_at = CURRENT_TIMESTAMP "
                        "WHERE id = ? AND status = 'running'",
                        (run_id,),
                    )
                if updated.rowcount == 1:
                    worker.add_event(
                        run_id,
                        session_id,
                        project_id,
                        "run.failed",
                        {"error": "internal error while saving the media result"},
                    )
        finally:
            if generation_thread is not None:
                generation_thread.join()
            conn.close()

    def _start_media_run(
        session: sqlite3.Row | dict[str, Any],
        payload: ChatSendRequest | RunCreateRequest,
        user: dict[str, Any],
        kind: str,
        generate_fn,
    ) -> dict[str, Any]:
        """Media generation can take minutes, so it must be VISIBLE and non-blocking:
        the run row + queued/started events are created immediately (typing indicator
        in chat, live row on Home) and a background thread finishes the work."""
        profile = profile_for_user(payload.profile_id, user)
        cur = db().execute(
            """
            INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home, kind, started_at, heartbeat_at)
            VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
            """,
            (
                session["id"],
                session["project_id"],
                user["id"],
                profile["id"],
                profile["runner_id"],
                payload.message,
                payload.model or profile["default_model"],
                profile["hermes_home"],
                f"media_{kind}",
            ),
        )
        run_id = _as_int(cur.lastrowid)
        app.state.worker.add_event(
            run_id,
            session["id"],
            session["project_id"],
            "run.queued",
            {
                "runner": profile["runner_id"],
                "kind": f"media_{kind}",
                "label": payload.message,
            },
        )
        app.state.worker.add_event(
            run_id, session["id"], session["project_id"], "run.started", {}
        )
        db().execute(
            "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (session["id"],),
        )
        database_path = str(
            (getattr(app.state, "config", {}) or {}).get("database_path") or ""
        )
        threading.Thread(
            target=_finish_media_run,
            args=(
                run_id,
                session["id"],
                session["project_id"],
                profile["name"],
                generate_fn,
                database_path,
            ),
            daemon=True,
            name=f"media-run-{run_id}",
        ).start()
        return {
            "run_id": run_id,
            "session_id": session["id"],
            "status": "queued",
            "media_action": kind,
        }

    def _maybe_complete_chat_media(
        session_id: int,
        payload: ChatSendRequest | RunCreateRequest,
        user: dict[str, Any],
    ) -> dict[str, Any] | None:
        media = _chat_media_kind(payload.message)
        if not media:
            return None
        session = session_for_user(session_id, user)
        # An existing session's project is authoritative. A payload slug is only
        # needed for the create-and-send endpoint before that session context exists.
        slug = _project_slug_for_session(session) or payload.project_slug
        if not slug:
            return None
        kind, prompt = media
        # Thin brief → clarify in THIS (main) chat with a compact form instead of
        # generating something generic. Answering re-issues the command (submit-as)
        # with the answers as the brief, so this same path runs again — now with enough
        # to go on.
        if kind in _MEDIA_BRIEF_FORMS and _media_brief_is_thin(payload.message):
            return _complete_media_ask(
                session, payload, user, kind, _MEDIA_BRIEF_FORMS[kind]
            )
        if kind == "image":
            cfg = _resolve_chat_image_gen()
            provider = image_providers.get_provider(cfg.get("provider"))
            caps = provider.capabilities or {}
            model = payload.model or cfg.get("model")
            # Images the user attached (the composer appends ![name](path) markdown) become
            # source/reference images when the provider can edit — so "/image … with this
            # logo" actually uses the logo instead of ignoring it. Strip the refs from the
            # prompt so the model gets clean instructions + the attached pixels.
            ref_paths = markdown_image_paths(prompt)
            clean_prompt = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", prompt).strip()
            sources: list[tuple[bytes, str | None]] = []
            if ref_paths and caps.get("imageEdit"):
                # Attachment refs are container-relative real paths (prune
                # #138); the Ops root stays as a fallback for reroute-era
                # refs re-sent from old drafts.
                sources = load_project_images(
                    _project_root(slug, user),
                    ref_paths,
                    fallback_root=_ops_root(slug, user),
                )
                if len(sources) > 1 and not caps.get("referenceImages"):
                    sources = sources[:1]
            image_bytes = sources[0][0] if sources else None
            image_mime = sources[0][1] if sources else None
            extra_images = sources[1:] or None
            gen_prompt = clean_prompt or (
                prompt
                if not ref_paths
                else "Compose an image using the attached reference image(s)."
            )
            # Attached images but the selected provider can't use them (text-to-image only).
            refs_ignored = bool(ref_paths) and not sources

            def generate_image(run_id: int) -> tuple[dict[str, Any], str]:
                raw = image_providers.generate(
                    provider.id,
                    cfg.get("apiKey"),
                    prompt=gen_prompt,
                    model=model,
                    image_bytes=image_bytes,
                    image_mime=image_mime,
                    extra_images=extra_images,
                    base_url=cfg.get("baseUrl"),
                )
                target, container_rel = _save_chat_media(
                    slug, user, run_id, subdir="images", extension=".png", data=raw
                )
                actions = ["open-design-studio", "use-as-reference"]
                artifact = {
                    "type": "image",
                    "title": target.name,
                    "path": container_rel,
                    "project_slug": slug,
                    "actions": actions,
                }
                text = (
                    f"Generated image artifact: `{container_rel}`. "
                    "Saved to the project Archive as a reusable deliverable."
                )
                if refs_ignored:
                    text += " Note: the attached image was not used as a reference — the selected image provider is text-to-image only. Pick a provider that supports image editing to compose with attachments."
                elif sources:
                    text += f" Used {len(sources)} attached image(s) as reference."
                text += " Open/Edit it in Design Studio or use it as a reference."
                return artifact, text

            return _start_media_run(session, payload, user, "image", generate_image)
        if kind == "video":
            # Same run/artifact machinery as /image - only the provider family and
            # the media folder differ. Video jobs are async at the provider, so the
            # client polls inside this background media run (heartbeats keep the
            # stale-run reaper away).
            cfg = media_settings.resolve_video_gen(db())
            provider = video_providers.get_provider(cfg.get("provider"))
            model = payload.model or cfg.get("model")
            # Attachments are not reference frames yet (no provider here advertises
            # imageToVideo), so strip the markdown refs from the brief.
            ref_paths = markdown_image_paths(prompt)
            clean_prompt = re.sub(r"!\[[^\]]*\]\([^)]+\)", "", prompt).strip()
            # An attachment-only brief must never ship the raw ![](path) markdown
            # to the provider as the prompt (the image branch guards this too).
            gen_prompt = clean_prompt or (
                "Generate a short video inspired by the attached reference image(s)."
                if ref_paths
                else prompt
            )

            def generate_video(run_id: int) -> tuple[dict[str, Any], str]:
                result = video_providers.generate(
                    provider.id,
                    cfg.get("apiKey"),
                    prompt=gen_prompt,
                    model=model,
                    base_url=cfg.get("baseUrl"),
                )
                target, container_rel = _save_chat_media(
                    slug,
                    user,
                    run_id,
                    subdir="videos",
                    extension=result.extension or ".mp4",
                    data=result.data,
                )
                artifact = {
                    # "video-file" is the app-wide vocabulary for a playable clip
                    # (Archive type filter, chat result card <video>, gallery badge).
                    "type": "video-file",
                    "title": target.name,
                    "path": container_rel,
                    "project_slug": slug,
                    "actions": [],
                }
                length = (
                    f" ({int(result.duration_seconds)}s)"
                    if result.duration_seconds
                    else ""
                )
                text = (
                    f"Generated video artifact{length}: `{container_rel}`. "
                    "Saved to the project Archive as a reusable deliverable."
                )
                if ref_paths:
                    text += " Note: attached images were not used - the selected video provider is text-to-video only."
                return artifact, text

            return _start_media_run(session, payload, user, "video", generate_video)
        if kind == "image-studio":
            # Seed a shell scene, then let the DESIGN AGENT compose it from the brief in
            # a linked design session — the draft arrives designed, not blank. Design
            # Studio applies the finished run when opened (appliedRunId recovery), or
            # streams it live if opened while the agent is still working.
            design_id, scene = design_scenes.scene_shell(prompt)
            design_session = create_session(
                SessionCreateRequest(
                    title=f"Design: {scene['title']}",
                    project_slug=slug,
                    profile_id=payload.profile_id,
                    mode="design",
                ),
                user,
            )
            scene["sessionId"] = design_session["id"]
            design_prompt = append_vision_references(
                design_scenes.design_run_message(scene, prompt),
                markdown_image_paths(prompt),
            )
            design_run = create_run(
                design_session["id"],
                RunCreateRequest(
                    message=design_prompt,
                    display_message=prompt,
                    profile_id=payload.profile_id,
                    model=payload.model,
                ),
                user,
            )
            project = visible_project(slug, user)
            with container_registry.container_mutation_lock(db(), project):
                # The draft lands in the mapped artifacts folder, and the
                # record path is the same container-relative path (#139).
                layout = layout_map.project_layout(db(), project)
                artifact = design_scenes.persist_draft(
                    layout.container_root,
                    layout.rel_paths["artifacts"],
                    design_id,
                    scene,
                    slug,
                    run_pending_id=design_run["run_id"],
                )
            text = f"Created Design Studio draft: `{artifact['path']}`. The design agent is composing it from your brief — open it in Design Studio to watch it land or edit."
            return _complete_media_run(
                session, payload, user, "image-studio", artifact, text
            )
        return None

    @app.post("/api/chat/send", status_code=202)
    def chat_send(
        payload: ChatSendRequest, user: dict[str, Any] = Depends(current_user)
    ):
        if payload.session_id is None:
            created = create_session(
                SessionCreateRequest(
                    title=payload.message[:60] or "New session",
                    project_slug=payload.project_slug,
                    profile_id=payload.profile_id,
                ),
                user,
            )
            session_id = created["id"]
        else:
            session_id = payload.session_id
        # Media interception happens inside create_run (shared with the session-runs
        # endpoint the chat UI posts to); project_slug rides along for new sessions.
        return create_run(
            session_id,
            RunCreateRequest(
                message=payload.message,
                profile_id=payload.profile_id,
                model=payload.model,
                project_slug=payload.project_slug,
            ),
            user,
        )

    @app.get("/api/sessions/{session_id}/events")
    def list_events(
        session_id: int, after_id: int = 0, user: dict[str, Any] = Depends(current_user)
    ):
        # Resume by events.id — the session-monotonic key. seq is per-run (it resets
        # to 1 each run), so it's NOT a valid session-level cursor.
        session_for_user(session_id, user)
        rows = (
            db()
            .execute(
                "SELECT * FROM events WHERE session_id = ? AND id > ? ORDER BY id ASC",
                (session_id, after_id),
            )
            .fetchall()
        )
        return {"events": [_event_payload(row) for row in rows]}

    @app.get("/api/dashboard")
    def dashboard(user: dict[str, Any] = Depends(current_user)):
        """Aggregated real-data summary for the Home dashboard."""
        from datetime import datetime as _dtm, timezone as _tz

        d = db()
        stale_seconds = _as_int(
            getattr(app.state, "config", {}).get("run_stale_seconds") or 60
        )
        active_runs_count = d.execute(
            "SELECT COUNT(DISTINCT session_id) AS c FROM runs WHERE "
            "((status = 'running' AND COALESCE(heartbeat_at, started_at, created_at) >= datetime('now', ?)) "
            "OR (status = 'queued' AND created_at >= datetime('now', ?)))",
            stale_params(stale_seconds),
        ).fetchone()["c"]
        counts = {
            "projects": d.execute("SELECT COUNT(*) AS c FROM projects").fetchone()["c"],
            "chats": d.execute("SELECT COUNT(*) AS c FROM sessions").fetchone()["c"],
            "activeRuns": active_runs_count,
        }
        jbs = {
            r["status"]: r["c"]
            for r in d.execute(
                "SELECT status, COUNT(*) AS c FROM jobs WHERE archived_at IS NULL GROUP BY status"
            ).fetchall()
        }
        jobs_by_status = {
            s: jbs.get(s, 0) for s in ("queued", "running", "review", "done")
        }
        recent = [
            dict(r)
            for r in d.execute(
                "SELECT s.id, s.title, s.workflow_id, s.updated_at, s.goal_status, s.mode, p.slug AS project_slug, "
                "(SELECT r.status FROM runs r WHERE r.session_id = s.id ORDER BY r.id DESC LIMIT 1) AS last_run_status "
                "FROM sessions s LEFT JOIN projects p ON p.id = s.project_id "
                "ORDER BY s.updated_at DESC LIMIT 7"
            ).fetchall()
        ]
        active_sessions = [
            dict(r)
            for r in d.execute(
                f"SELECT s.id, s.title, s.workflow_id, s.updated_at, p.slug AS project_slug, "
                "MAX(COALESCE(r.heartbeat_at, r.started_at, r.created_at)) AS last_active_at "
                "FROM runs r JOIN sessions s ON s.id = r.session_id "
                "LEFT JOIN projects p ON p.id = s.project_id "
                f"WHERE {active_run_clause('r')} "
                "GROUP BY s.id ORDER BY last_active_at DESC LIMIT 5",
                stale_params(stale_seconds),
            ).fetchall()
        ]
        projects = [
            dict(r)
            for r in d.execute(
                "SELECT p.id, p.slug, p.name, p.path, p.path_identity, p.visibility, "
                "(SELECT COUNT(*) FROM sessions s WHERE s.project_id = p.id) AS chats, "
                "(SELECT MAX(updated_at) FROM sessions s WHERE s.project_id = p.id) AS last_activity "
                "FROM projects p ORDER BY last_activity DESC"
            ).fetchall()
        ]
        workflows_out = [
            {
                "id": r["id"],
                "name": r["name"],
                "category": r["category"],
                "steps": len(_decode_json(r["steps"] or "[]")),
            }
            for r in d.execute(
                "SELECT id, name, category, steps FROM workflows WHERE graph IS NULL AND status != 'archived' ORDER BY updated_at DESC, id DESC LIMIT 6"
            ).fetchall()
        ]
        now_local = _dtm.now()
        schedules_out = []
        for r in d.execute(
            "SELECT sc.id, sc.cron, sc.enabled, w.name AS wf_name FROM schedules sc "
            "LEFT JOIN workflows w ON w.id = sc.workflow_id ORDER BY sc.enabled DESC, sc.id DESC LIMIT 6"
        ).fetchall():
            nxt = wf.next_cron_after(r["cron"], now_local) if r["enabled"] else None
            schedules_out.append(
                {
                    "id": r["id"],
                    "workflow_name": r["wf_name"] or "Workflow",
                    "cron": r["cron"],
                    "cadence": wf.cadence_human(r["cron"]),
                    "enabled": bool(r["enabled"]),
                    "next_run": nxt.isoformat() if nxt else None,
                }
            )
        review_count = d.execute(
            "SELECT COUNT(*) AS c FROM jobs WHERE status = 'review' AND archived_at IS NULL"
        ).fetchone()["c"]
        review_jobs = [
            dict(r)
            for r in d.execute(
                "SELECT j.id, j.title, j.updated_at, j.workflow_id, j.engine, p.slug AS project_slug, w.name AS workflow_name "
                "FROM jobs j LEFT JOIN projects p ON p.id = j.project_id LEFT JOIN workflows w ON w.id = j.workflow_id "
                "WHERE j.status = 'review' AND j.archived_at IS NULL ORDER BY j.updated_at DESC, j.id DESC LIMIT 5"
            ).fetchall()
        ]

        recent_artifacts: list[dict[str, Any]] = []
        for p in projects[:12]:
            layout = layout_map.try_project_layout(d, p)
            if layout is None or not layout.container_root.is_dir():
                continue
            # Container-relative record language (#139): container-rooted
            # scan through the layout map.
            root = layout.container_root
            deliverable_rels = layout.deliverable_dir_rels()
            # Reuse the bounded/pruned artifact scanner used by run results. The
            # old dashboard rglob walked every descendant on every Home poll and
            # had a second, drifting type classifier.
            for artifact in scan_project_artifacts(
                root,
                0.0,
                artifacts_rel=layout.rel_paths["artifacts"],
                deliverable_rels=deliverable_rels,
            ):
                rel = str(artifact.get("path") or "")
                parts = Path(rel).parts
                if (
                    not parts
                    or not any(
                        rel.startswith(f"{dr}/") for dr in deliverable_rels
                    )
                    or "renders" in parts
                ):
                    continue
                target = root / rel
                if artifact.get("type") == "design" and target.is_dir():
                    target = target / "scene.json"
                elif artifact.get("type") == "app" and target.is_dir():
                    target = target / "package.json"
                try:
                    updated_at = _dtm.fromtimestamp(
                        target.stat().st_mtime, _tz.utc
                    ).isoformat()
                except OSError:
                    continue
                recent_artifacts.append(
                    {
                        "type": artifact["type"],
                        "title": artifact.get("title") or target.name,
                        "path": rel,
                        "project_slug": p["slug"],
                        "updated_at": updated_at,
                    }
                )
        recent_artifacts.sort(key=lambda a: a["updated_at"], reverse=True)
        recent_artifacts = recent_artifacts[:6]
        failed_runs_24h = d.execute(
            "SELECT COUNT(*) AS c FROM runs WHERE status = 'failed' AND created_at >= datetime('now','-24 hours')"
        ).fetchone()["c"]
        stale_runs = d.execute(
            "SELECT COUNT(*) AS c FROM runs WHERE status IN ('queued','running') AND NOT "
            "((status = 'running' AND COALESCE(heartbeat_at, started_at, created_at) >= datetime('now', ?)) "
            "OR (status = 'queued' AND created_at >= datetime('now', ?)))",
            stale_params(stale_seconds),
        ).fetchone()["c"]
        runners = detect_runners(
            path_env=str(cfg.get("_runtime_path") or ""),
            create_shim=False,
        )
        system_health = {
            "activeRuns": active_runs_count,
            "failedRuns24h": failed_runs_24h,
            "staleRuns": stale_runs,
            "runnersReady": sum(1 for r in runners if r.get("runnable")),
            "runnersTotal": sum(
                1 for r in runners if r.get("hasAdapter") and not r.get("detectionOnly")
            ),
        }
        # Runs currently blocked waiting for the user's approval (latest event is an
        # approval.request that hasn't been resolved). Usually empty when auto-approve
        # is on, but surfaces cross-project on Home when it's off.
        pending_approvals = [
            dict(r)
            for r in d.execute(
                "SELECT s.id, s.title, p.slug AS project_slug "
                "FROM runs r JOIN sessions s ON s.id = r.session_id "
                "LEFT JOIN projects p ON p.id = s.project_id "
                "WHERE r.status = 'running' "
                "AND (SELECT e.type FROM events e WHERE e.run_id = r.id ORDER BY e.seq DESC LIMIT 1) = 'approval.request' "
                "GROUP BY s.id ORDER BY r.id DESC LIMIT 5"
            ).fetchall()
        ]
        # Auth/readiness of the selected media providers + runners in use, cached and
        # refreshed off the request path (checks shell out to CLIs). Gated off in unit
        # tests via start_worker so no check threads spawn there.
        app_cfg = getattr(app.state, "config", {}) or {}
        auth_checks_enabled = bool(
            app_cfg.get(
                "auth_health_checks",
                app_cfg.get("start_worker", True),
            )
        )
        auth_health = auth_health_mod.snapshot(
            str(app_cfg.get("database_path") or ""),
            enabled=auth_checks_enabled,
        )
        return {
            "counts": counts,
            "jobsByStatus": jobs_by_status,
            "recent": recent,
            "activeSessions": active_sessions,
            "projects": projects,
            "workflows": workflows_out,
            "schedules": schedules_out,
            "reviewCount": review_count,
            "reviewJobs": review_jobs,
            "recentArtifacts": recent_artifacts,
            "systemHealth": system_health,
            "pendingApprovals": pending_approvals,
            "authHealth": auth_health,
        }

    @app.get("/api/runs/active")
    def active_runs(user: dict[str, Any] = Depends(current_user)):
        """Sessions with an in-flight run, so the sidebar can show a thinking
        indicator that survives navigating away from the chat view."""
        stale_seconds = _as_int(
            getattr(app.state, "config", {}).get("run_stale_seconds") or 60
        )
        rows = (
            db()
            .execute(
                "SELECT DISTINCT session_id FROM runs WHERE "
                "((status = 'running' AND COALESCE(heartbeat_at, started_at, created_at) >= datetime('now', ?)) "
                "OR (status = 'queued' AND created_at >= datetime('now', ?)))",
                stale_params(stale_seconds),
            )
            .fetchall()
        )
        return {"session_ids": [r["session_id"] for r in rows]}

    @app.get("/api/sessions/{session_id}/events/stream")
    async def stream_events(
        request: Request, session_id: int, after_id: int = 0, token: str = ""
    ):
        user = user_from_token_query(
            token or request.cookies.get("proxima_session", "")
        )
        session_for_user(session_id, user)
        resume_after = _sse_resume_cursor(
            after_id,
            request.headers.get("last-event-id"),
        )
        events = _stream_session_events(
            app,
            request,
            session_id,
            resume_after,
            db,
        )
        return StreamingResponse(events, media_type="text/event-stream")

    @app.websocket("/api/ws/terminal")
    async def ws_terminal(websocket: WebSocket, token: str = "", project: str = ""):
        """In-browser PTY shell (like SSH from the cockpit). Auth via ?token= or the
        proxima_session cookie — a valid session is always required. cwd = project path
        or workspace."""
        # Require a valid session (cookie or ?token=) — same stance as ws_events + the
        # SSE stream. The FE always holds a proxima_session cookie (from /auth/auto or
        # login), so no owner fallback is needed. (A historical config-flag fallback
        # could have opened the terminal without the password; it is gone.)
        user = _websocket_user(websocket, token)
        if not user:
            await websocket.close(code=4401)
            return
        cwd = str(Path(cfg["workspace_root"]))
        activity_lease = None
        if project:
            try:
                p = visible_project(project, user)
            except HTTPException as exc:
                await websocket.close(code=4404 if exc.status_code == 404 else 4403)
                return
            except Exception:
                logging.getLogger("proxima.api").exception(
                    "terminal project lookup failed"
                )
                await websocket.close(code=1011)
                return
            if not p.get("path"):
                await websocket.close(code=4404)
                return
            with container_registry.container_mutation_lock(db(), p):
                activity_lease = container_registry.acquire_container_activity_lease(
                    db(),
                    p,
                )
                try:
                    cwd = str(_project_root(project, user))
                except BaseException:
                    activity_lease.release()
                    raise
        try:
            Path(cwd).mkdir(parents=True, exist_ok=True)
            await websocket.accept()
            term = TerminalSession(
                cwd,
                activity_lease=activity_lease,
            )
            term.start()
        except Exception:
            if activity_lease is not None:
                activity_lease.release()
            raise
        loop = asyncio.get_event_loop()

        async def pump_out():
            while True:
                data = await loop.run_in_executor(None, term.read, 65536)
                if not data:
                    break
                try:
                    await websocket.send_bytes(data)
                except Exception:
                    break
            try:
                await websocket.close()
            except Exception:
                pass

        out_task = asyncio.create_task(pump_out())
        try:
            while True:
                try:
                    msg = await asyncio.wait_for(
                        websocket.receive(),
                        timeout=0.25,
                    )
                except asyncio.TimeoutError:
                    continue
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes") is not None:
                    term.write(msg["bytes"])
                elif msg.get("text"):
                    t = msg["text"]
                    if t.startswith("{"):
                        try:
                            j = _decode_json(t)
                            if j.get("type") == "resize":
                                term.resize(
                                    _as_int(j.get("rows", 24)),
                                    _as_int(j.get("cols", 80)),
                                )
                            elif j.get("type") == "input":
                                term.write(str(j.get("data", "")).encode())
                            else:
                                term.write(t.encode())
                        except Exception:
                            term.write(t.encode())
                    else:
                        term.write(t.encode())
        except WebSocketDisconnect:
            pass
        finally:
            close_result = None
            try:
                close_result = term.close()
            except Exception:
                logging.getLogger("proxima.api").exception(
                    "terminal process group shutdown failed"
                )
            out_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await out_task
            child_reaped = (
                bool(getattr(close_result, "child_reaped", close_result))
                if close_result is not None
                else False
            )
            if activity_lease is not None:
                if child_reaped:
                    activity_lease.release()
                else:
                    container_registry.retain_activity_lease(
                        activity_lease,
                        pid=getattr(close_result, "pid", None),
                        start_identity=getattr(
                            close_result,
                            "start_identity",
                            None,
                        ),
                        tree=getattr(close_result, "writer_tree", None),
                    )

    @app.websocket("/api/ws/sessions/{session_id}")
    async def ws_events(
        websocket: WebSocket, session_id: int, token: str = "", after_id: int = 0
    ):
        user = _websocket_user(websocket, token)
        if not user:
            await websocket.close(code=4401)
            return
        session_for_user(session_id, user)
        await websocket.accept()
        hub = app.state.hub
        ev = hub.subscribe(session_id)
        # Resume from the client's cursor (events.id) so a reconnect doesn't replay
        # the whole session transcript. Mirrors the SSE sibling's after_id.
        last_id = after_id
        try:
            while True:
                ev.clear()
                rows = (
                    db()
                    .execute(
                        "SELECT * FROM events WHERE session_id=? AND id>? ORDER BY id ASC",
                        (session_id, last_id),
                    )
                    .fetchall()
                )
                for row in rows:
                    last_id = row["id"]
                    await websocket.send_json(_event_payload(row))
                try:
                    await asyncio.wait_for(ev.wait(), timeout=15)
                except asyncio.TimeoutError as _exc:
                    pass
        except WebSocketDisconnect:
            return
        finally:
            hub.unsubscribe(session_id, ev)

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: int, user: dict[str, Any] = Depends(current_user)):
        row = db().execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="run not found")
        session_for_user(row["session_id"], user)
        return dict(row)

    @app.delete("/api/runs/{run_id}")
    def delete_run(run_id: int, user: dict[str, Any] = Depends(current_user)):
        row = db().execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="run not found")
        session_for_user(row["session_id"], user)
        if row["status"] in ("queued", "running"):
            raise HTTPException(
                status_code=409, detail="cancel the run before deleting it"
            )
        output_paths: set[str] = set()
        for m in (
            db()
            .execute("SELECT output_links FROM messages WHERE run_id = ?", (run_id,))
            .fetchall()
        ):
            try:
                for a in _decode_json(m["output_links"] or "[]"):
                    if a.get("path"):
                        output_paths.add(str(a["path"]))
            except Exception:
                pass
        first_msg = (
            db()
            .execute("SELECT MIN(id) AS id FROM messages WHERE run_id = ?", (run_id,))
            .fetchone()["id"]
        )
        if first_msg:
            db().execute(
                "DELETE FROM messages WHERE id = (SELECT MAX(id) FROM messages WHERE session_id = ? AND role = 'user' AND id < ?)",
                (row["session_id"], first_msg),
            )
        db().execute("DELETE FROM messages WHERE run_id = ?", (run_id,))
        db().execute("DELETE FROM events WHERE run_id = ?", (run_id,))
        db().execute("DELETE FROM runs WHERE id = ?", (run_id,))
        if output_paths:
            update_produced_artifacts(
                db(),
                row["session_id"],
                lambda current: [
                    a for a in current if a.get("path") not in output_paths
                ],
            )
        db().execute(
            "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (row["session_id"],),
        )
        return {"ok": True, "run_id": run_id}

    @app.post("/api/runs/{run_id}/cancel")
    def cancel_run(run_id: int, user: dict[str, Any] = Depends(current_user)):
        row = db().execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="run not found")
        session_for_user(row["session_id"], user)
        job = (
            db()
            .execute(
                "SELECT j.* FROM sessions s JOIN jobs j ON j.id = s.job_id "
                "WHERE s.id = ?",
                (row["session_id"],),
            )
            .fetchone()
        )
        # Whole-job cancel applies to Master-origin Tasks (any engine, as
        # before) and to plain linear Tasks (K2: previously left 'running'
        # until the reaper recorded an honest cancel as 'failed (Job
        # stalled)'). Non-Master GRAPH jobs are excluded: a node run cancel is
        # a node-level operation there and must not tear down sibling branches
        # (locked by test_cancel_of_a_graph_node_run_leaves_sibling_and_job_intact).
        whole_job = job is not None and (
            job["origin_master_session_id"] is not None
            or str(job["engine"] or "linear") == "linear"
        )
        # Flip the job BEFORE the run: the orphan-job reaper only fails jobs
        # that are still 'running' with no active run, so cancelling the job
        # first closes the race where an honest user-cancel was recorded later
        # as 'failed (Job stalled)'. The EXISTS guard ties the job flip to this
        # run still being cancellable, same as the run UPDATE below.
        job_cancelled = False
        if whole_job:
            job_cancelled = (
                db()
                .execute(
                    "UPDATE jobs SET status = 'cancelled', "
                    "finished_at = CURRENT_TIMESTAMP, "
                    "blocked_reason = NULL, updated_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND status IN ('queued', 'running') "
                    "AND EXISTS ("
                    "SELECT 1 FROM runs WHERE id = ? AND status IN ('queued', 'running')"
                    ")",
                    (job["id"], run_id),
                )
                .rowcount
                > 0
            )
        changed = (
            db()
            .execute(
                "UPDATE runs SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status IN ('queued','running')",
                (run_id,),
            )
            .rowcount
            > 0
        )
        queued = []
        job_cancelled_runs = []
        collab_cancelled = []
        collab_row = None
        if changed:
            if str(row["kind"]).startswith("message_review"):
                db().execute(
                    "UPDATE message_reviews SET status = 'cancelled', updated_at = CURRENT_TIMESTAMP "
                    "WHERE run_id = ? AND status IN ('queued', 'running')",
                    (run_id,),
                )
            queued = (
                db()
                .execute(
                    "SELECT id FROM runs WHERE session_id = ? AND id != ? AND status = 'queued'",
                    (row["session_id"], run_id),
                )
                .fetchall()
            )
            db().execute(
                "UPDATE runs SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP "
                "WHERE session_id = ? AND id != ? AND status = 'queued'",
                (row["session_id"], run_id),
            )
            if str(row["kind"]).startswith("collab_"):
                collab_row = (
                    db()
                    .execute(
                        "SELECT * FROM prompt_collaborations WHERE parent_run_id = ? OR id = ?",
                        (run_id, row["collaboration_id"]),
                    )
                    .fetchone()
                )
                if collab_row:
                    collab_cancelled = (
                        db()
                        .execute(
                            "SELECT * FROM runs WHERE collaboration_id = ? AND id != ? AND (? IS NULL OR id != ?) AND status IN ('queued','running','cancelled')",
                            (
                                collab_row["id"],
                                run_id,
                                collab_row["parent_run_id"],
                                collab_row["parent_run_id"],
                            ),
                        )
                        .fetchall()
                    )
                    db().execute(
                        "UPDATE runs SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP WHERE collaboration_id = ? AND id != ? AND (? IS NULL OR id != ?) AND status IN ('queued','running')",
                        (
                            collab_row["id"],
                            run_id,
                            collab_row["parent_run_id"],
                            collab_row["parent_run_id"],
                        ),
                    )
                    # Guarded (request-thread side of the worker race): only cancel a
                    # still-live collaboration — never flip one the worker just finished.
                    state.guarded_transition(
                        db(),
                        "prompt_collaborations",
                        _as_int(collab_row["id"]),
                        "cancelled",
                        state.non_terminal(state.COLLABORATION),
                        set_extra="updated_at = CURRENT_TIMESTAMP",
                    )
            if whole_job:
                job_cancelled_runs = (
                    db()
                    .execute(
                        "SELECT r.* FROM runs r JOIN sessions s "
                        "ON s.id = r.session_id "
                        "WHERE s.job_id = ? AND r.id != ? "
                        "AND r.status IN ('queued', 'running')",
                        (job["id"], run_id),
                    )
                    .fetchall()
                )
                if job_cancelled:
                    # The delegation ledger must not keep retrying or showing
                    # 'started' for a cancelled Task. start_state has no
                    # 'cancelled' value (CHECK constraint), so record the
                    # terminal state with an honest reason.
                    db().execute(
                        "UPDATE task_delegations SET start_requested = 0, "
                        "start_state = 'failed', "
                        "last_start_error = 'Task cancelled by owner', "
                        "updated_at = CURRENT_TIMESTAMP "
                        "WHERE job_id = ? AND start_state != 'failed'",
                        (job["id"],),
                    )
                    db().execute(
                        "UPDATE runs SET status = 'cancelled', "
                        "finished_at = CURRENT_TIMESTAMP "
                        "WHERE session_id IN ("
                        "SELECT id FROM sessions WHERE job_id = ?"
                        ") AND status IN ('queued', 'running')",
                        (job["id"],),
                    )
                    db().execute(
                        "UPDATE node_states SET status = 'failed', "
                        "error = 'Task cancelled by owner', "
                        "finished_at = CURRENT_TIMESTAMP, "
                        "updated_at = CURRENT_TIMESTAMP "
                        "WHERE job_id = ? "
                        "AND status IN ('pending', 'ready', 'running', 'stale')",
                        (job["id"],),
                    )
        if changed:
            app.state.worker.add_event(
                run_id, row["session_id"], row["project_id"], "run.cancelled", {}
            )
        notified: set[int] = set()
        for q in [*collab_cancelled, *queued, *job_cancelled_runs]:
            qid = _as_int(q["id"])
            if qid in notified:
                continue
            notified.add(qid)
            q_session_id = (
                q["session_id"] if "session_id" in q.keys() else row["session_id"]
            )
            q_project_id = (
                q["project_id"] if "project_id" in q.keys() else row["project_id"]
            )
            app.state.worker.add_event(
                qid, q_session_id, q_project_id, "run.cancelled", {}
            )
            if (
                collab_row is not None
                and "collaboration_id" in q.keys()
                and q["collaboration_id"] == collab_row["id"]
                and q["kind"] not in ("collab_brainstorm", "collab_debate")
            ):
                profile = (
                    db()
                    .execute("SELECT * FROM profiles WHERE id = ?", (q["profile_id"],))
                    .fetchone()
                )
                if profile:
                    app.state.worker.add_event(
                        qid,
                        q_session_id,
                        q_project_id,
                        "collaboration.child.cancelled",
                        collaboration_card_payload(
                            dict(collab_row),
                            qid,
                            dict(profile),
                            q["collaboration_role"],
                            "cancelled",
                        ),
                    )
            app.state.worker.cancel(qid)
        if changed:
            app.state.worker.cancel(run_id)
        if job_cancelled:
            app.state.task_delegation.prerequisite_changed(
                int(job["id"]),
                connection=db(),
            )
        session = (
            db()
            .execute(
                "SELECT mode FROM sessions WHERE id = ?",
                (row["session_id"],),
            )
            .fetchone()
        )
        if changed and session and session["mode"] == "master":
            with app.state.db_lock:
                changed_focus = master_focus.apply_pending_if_idle(
                    db(),
                    master_session_id=row["session_id"],
                )
            if changed_focus:
                app.state.hub.notify(row["session_id"])
        fresh = (
            db().execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
        )
        return {
            "ok": True,
            "run_id": run_id,
            "status": fresh["status"] if fresh else row["status"],
        }

    @app.post("/api/runs/{run_id}/permission")
    def respond_permission(
        run_id: int,
        payload: PermissionResponse,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Deliver the user's interactive card choice back to the waiting agent."""
        row = db().execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="run not found")
        session_for_user(row["session_id"], user)
        if row["status"] != "running":
            raise HTTPException(
                status_code=409, detail="run is not waiting for permission"
            )
        ok = app.state.worker.resolve_permission(
            run_id, payload.request_id, payload.option_id
        )
        return {"ok": ok, "run_id": run_id}
