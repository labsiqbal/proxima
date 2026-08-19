"""ICM stage routes (model 3): list/scaffold stages and the owner-set active gate.

Stage contracts live on disk under ``<ops>/stages/NN_<slug>/``; the active
stage lives in ``app_settings``. Follows the register() pattern of
routes/wiki.py; reading or editing a CONTEXT.md body goes through the Files
API like any other project file - no dedicated endpoint.
"""
from __future__ import annotations

import json
from typing import Any

from fastapi import Depends, HTTPException

from .. import container_registry, icm_stages
from ..schemas import IcmActiveStageRequest, IcmStageCreateRequest


def register(app, deps):
    db = deps["db"]
    current_user = deps["current_user"]
    visible_project = deps["visible_project"]

    def _project_ops(slug: str, user: dict[str, Any]):
        project = visible_project(slug, user)
        try:
            ops = container_registry.ops_root(db(), project)
        except container_registry.ContainerBoundaryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return project, ops

    def _payload(project: dict[str, Any], ops) -> dict[str, Any]:
        return {
            "stages": icm_stages.scan_stages(ops),
            "active": icm_stages.active_stage(db(), project["id"]),
        }

    @app.get("/api/projects/{slug}/stages")
    def project_stages(slug: str, user: dict[str, Any] = Depends(current_user)):
        """The project's ICM stages (NN-sorted) plus the active stage slug.
        A project without stages returns an empty list and ``active: null`` -
        ad-hoc work, exactly as before."""
        project, ops = _project_ops(slug, user)
        return _payload(project, ops)

    @app.post("/api/projects/{slug}/stages", status_code=201)
    def project_stage_scaffold(
        slug: str,
        payload: IcmStageCreateRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Scaffold stages/NN_<slug>/ (CONTEXT.md template + output/) and
        return the fresh list payload."""
        project, ops = _project_ops(slug, user)
        try:
            icm_stages.scaffold_stage(ops, payload.name)
        except icm_stages.IcmStageError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return _payload(project, ops)

    @app.put("/api/projects/{slug}/stages/active")
    def project_stage_active(
        slug: str,
        payload: IcmActiveStageRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        """The owner's stage boundary gate: set (or clear, with null) the
        active stage. Every transition is audit-logged from -> to."""
        project, ops = _project_ops(slug, user)
        conn = db()
        before = icm_stages.active_stage(conn, project["id"])
        try:
            after = icm_stages.set_active_stage(conn, project["id"], ops, payload.stage)
        except icm_stages.IcmStageError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if after != before:
            conn.execute(
                "INSERT INTO audit_log(actor_user_id, action, target_type, target_id, metadata) VALUES (?, 'icm_stage.set_active', 'icm_stage', ?, ?)",
                (user["id"], slug, json.dumps({"from": before, "to": after})),
            )
        return _payload(project, ops)
