"""File, design-image, artifact, and app-runner routes for the Proxima API.

Extracted via the register() pattern — handler bodies verbatim. No behavior change.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

from fastapi import Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response

from .. import apprunner, container_registry, file_targets, fsapi, layout_map
from .. import app_settings
from .. import auth_health
from .. import higgsfield
from .. import image_providers
from .. import media_settings
from .. import refusals
from .. import video_providers
from .. import cf_hostnames
from ..auth import hash_token, iso_now
from ..artifacts import scan_project_artifacts, update_produced_artifacts
from ..preview_proxy import (
    PreviewConnectionRejected,
    PreviewUpstreamError,
    proxy_http_request,
)
from ..schemas import (
    AppStartRequest,
    AppStatusResponse,
    FileWriteRequest,
    FsPathRequest,
    FsRenameRequest,
    PreviewModeRequest,
)
from ..target_preview import (
    PreviewArea,
    is_active_preview_media_type,
    is_html_preview_media_type,
    preview_headers,
    preview_media_type,
)

logger = logging.getLogger("proxima.api")


class _LeaseGroup:
    """Writer-activity lease wrapper for one launch effect."""

    def __init__(self, *, activity: Any | None = None) -> None:
        self._activity = activity
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        activity = self._activity
        self._activity = None
        if activity is not None:
            activity.release()

    def finish(
        self,
        *,
        process_exited: bool,
        pid: int | None = None,
        start_identity: str | None = None,
        tree: Any | None = None,
    ) -> None:
        if self._released:
            return
        self._released = True
        activity = self._activity
        self._activity = None
        # Launcher exit alone is not writer-tree exit. When a tree handle is
        # present, only release once it proves clear; otherwise retain.
        tree_clear = True
        if tree is not None:
            try:
                tree_clear = tree.exited() is True
            except Exception:
                tree_clear = False
        if process_exited and tree_clear:
            if activity is not None:
                activity.release()
            return
        if activity is not None:
            container_registry.retain_activity_lease(
                activity,
                pid=pid,
                start_identity=start_identity,
                tree=tree,
            )

    def guard_process(
        self,
        command: list[str],
    ) -> tuple[list[str], dict[str, Any]]:
        if self._activity is not None:
            guard = getattr(self._activity, "guard_process", None)
            if guard is not None:
                return guard(command)
        return command, {}

    def mark_process_started(self) -> None:
        if self._activity is not None:
            mark = getattr(self._activity, "mark_process_started", None)
            if mark is not None:
                mark()


def register(app, deps):
    db = deps["db"]
    cfg = deps["cfg"]
    current_user = deps["current_user"]
    visible_project = deps["visible_project"]
    session_for_user = deps["session_for_user"]
    _project_root = deps["_project_root"]
    _ops_root = deps["_ops_root"]

    @contextmanager
    def _project_mutation(slug: str, user: dict[str, Any]):
        project = visible_project(slug, user)
        with container_registry.container_mutation_lock(db(), project):
            yield project

    def _owner_session(request: Request, *, bearer_only: bool = False) -> str:
        authorization = request.headers.get("authorization", "")
        token = (
            authorization.removeprefix("Bearer ").strip()
            if authorization.startswith("Bearer ")
            else ""
        )
        if not token and not bearer_only:
            token = request.cookies.get("proxima_session", "")
        if not token:
            raise HTTPException(
                status_code=401,
                detail=(
                    "active preview changes require owner authorization"
                    if bearer_only
                    else "preview owner session is unavailable"
                ),
            )
        token_hash = hash_token(token)
        session = db().execute(
            "SELECT 1 FROM auth_sessions "
            "WHERE token_hash = ? AND revoked_at IS NULL "
            "AND (expires_at IS NULL OR expires_at > ?)",
            (token_hash, iso_now()),
        ).fetchone()
        if session is None:
            raise HTTPException(
                status_code=401,
                detail="preview owner session is invalid or expired",
            )
        return token_hash

    def _resolved_file(
        slug: str,
        user: dict[str, Any],
        *,
        path: str = "",
        target: Any = "",
        project: Any | None = None,
        context: file_targets.FileTargetContext | None = None,
    ) -> file_targets.ResolvedFile:
        selected_project = project or visible_project(slug, user)
        try:
            return file_targets.resolve_request(
                db(),
                selected_project,
                path=path,
                target=target,
                context=context,
            )
        except (
            container_registry.ContainerBoundaryError,
            file_targets.FileTargetError,
        ) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    def _file_root(
        slug: str,
        user: dict[str, Any],
    ) -> Path:
        """The read-only Container-inspection root (``root_side=container``)."""
        return _project_root(slug, user)

    def _audit_fs(user: dict[str, Any], action: str, slug: str, path: str) -> None:
        """Project-scoped path audit (file writes, app starts, tree ops)."""
        _audit(user, action, "project", slug, {"path": path})

    def _audit(
        user: dict[str, Any],
        action: str,
        target_type: str,
        target_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Generic audit row. Metadata is stored once as JSON — never pre-stringified."""
        db().execute(
            "INSERT INTO audit_log(actor_user_id, action, target_type, target_id, metadata) VALUES (?, ?, ?, ?, ?)",
            (user["id"], action, target_type, target_id, json.dumps(metadata or {})),
        )

    @app.get("/api/projects/{slug}/tree")
    def project_tree(
        slug: str,
        path: str = "",
        target: str = "",
        root_side: Literal["virtual", "container"] = "virtual",
        user: dict[str, Any] = Depends(current_user),
    ):
        try:
            if root_side == "container":
                root = _file_root(slug, user)
                return {"path": path, "entries": fsapi.list_tree(root, path)}
            # Files browses the real disk (prune #138): every listing - the
            # root included - is the literal folder as it exists, with each
            # entry carrying its authoritative Area target. The Ops folder is
            # a normal directory entry; nothing is overlaid or shadowed.
            project = visible_project(slug, user)
            context = file_targets.target_context(db(), project)
            resolved = _resolved_file(
                slug,
                user,
                path=path,
                target=target,
                project=project,
                context=context,
            )
            return {
                "path": path or resolved.locator.path,
                "target": resolved.locator.payload(),
                "entries": file_targets.add_targets(
                    db(),
                    project,
                    fsapi.list_tree(resolved.root, resolved.locator.path),
                    resolved.path,
                    root=resolved.root,
                    context=context,
                ),
            }
        except (
            container_registry.ContainerBoundaryError,
            file_targets.FileTargetError,
            fsapi.FsError,
        ) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/projects/{slug}/reference-files")
    def project_reference_files(
        slug: str,
        limit: int = Query(
            default=fsapi.REFERENCE_MAX_RESULTS, ge=1, le=fsapi.REFERENCE_MAX_RESULTS
        ),
        user: dict[str, Any] = Depends(current_user),
    ):
        """Safe, path-only project file index for @-reference autocomplete."""
        container = _project_root(slug, user)
        ops = _ops_root(slug, user)
        if container.resolve() == ops.resolve():
            files, truncated = fsapi.list_reference_files(container, limit=limit)
            return {"files": files, "truncated": truncated}
        container_files, container_truncated = fsapi.list_reference_files(
            container, limit=limit
        )
        # Ops files are listed separately so durable notes stay present under
        # the cap, but every path is the real container-relative one (prune
        # #138): an ops/wiki note is `ops/wiki/...`, never a virtual `wiki/...`.
        ops_files, ops_truncated = fsapi.list_reference_files(ops, limit=limit)
        try:
            ops_prefix = f"{ops.relative_to(container).as_posix()}/"
        except ValueError:
            ops_prefix = None
        merged = {item["path"]: item for item in container_files}
        if ops_prefix is not None:
            merged.update(
                {
                    f"{ops_prefix}{item['path']}": {
                        **item,
                        "path": f"{ops_prefix}{item['path']}",
                    }
                    for item in ops_files
                }
            )
        files = sorted(merged.values(), key=lambda item: item["path"].casefold())
        truncated = container_truncated or ops_truncated or len(files) > limit
        return {"files": files[:limit], "truncated": truncated}

    @app.get("/api/projects/{slug}/file")
    def project_read_file(
        slug: str,
        path: str = "",
        target: str = "",
        root_side: Literal["virtual", "container"] = "virtual",
        user: dict[str, Any] = Depends(current_user),
    ):
        if root_side == "container":
            if not path:
                raise HTTPException(status_code=400, detail="file path is required")
            root = _file_root(slug, user)
            try:
                return {"path": path, "content": fsapi.read_file(root, path)}
            except fsapi.FsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        resolved = _resolved_file(slug, user, path=path, target=target)
        if not resolved.locator.path:
            raise HTTPException(status_code=400, detail="file path is required")
        try:
            return {
                "path": path or resolved.locator.path,
                "target": resolved.locator.payload(),
                "content": fsapi.read_file(
                    resolved.root,
                    resolved.locator.path,
                ),
            }
        except fsapi.FsError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/projects/{slug}/file")
    def project_write_file(
        slug: str,
        payload: FileWriteRequest,
        path: str = "",
        target: str = "",
        root_side: Literal["virtual"] = "virtual",
        user: dict[str, Any] = Depends(current_user),
    ):
        _ = root_side  # mutations stay on the virtual/FileTarget path only
        with _project_mutation(slug, user) as project:
            resolved = _resolved_file(
                slug, user, path=path, target=target, project=project
            )
            if not resolved.locator.path:
                raise HTTPException(status_code=400, detail="file path is required")
            try:
                fsapi.write_file(
                    resolved.root,
                    resolved.locator.path,
                    payload.content,
                )
            except fsapi.FsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            # Editing an identity source doc (AGENTS.md / README.md /
            # HANDOFF.md / legacy container.md - prune C5) refreshes the
            # registry projection immediately; the change-detection hash
            # makes a non-identity write a no-op.
            if Path(resolved.locator.path).name in (
                container_registry.IDENTITY_DOC_BASENAMES
            ):
                container_registry.refresh_registry_projection(db(), project)
            _audit_fs(user, "file.write", slug, resolved.locator.path)
            return {
                "ok": True,
                "path": path or resolved.locator.path,
                "target": resolved.locator.payload(),
            }

    @app.post("/api/projects/{slug}/upload")
    async def project_upload(
        slug: str,
        file: UploadFile = File(...),
        dir: str = "uploads",
        user: dict[str, Any] = Depends(current_user),
    ):
        name = Path(file.filename or "file").name or "file"
        folder = (dir or "uploads").strip("/") or "uploads"
        max_bytes = int(cfg.get("max_upload_bytes") or 100 * 1024 * 1024)
        written = 0
        # Stage the full upload outside the project mutation lock so a slow client
        # cannot hold Container writers while bytes are still arriving.
        with tempfile.SpooledTemporaryFile(
            max_size=min(max_bytes, 8 * 1024 * 1024),
            mode="w+b",
        ) as staged:
            while chunk := await file.read(1024 * 1024):
                written += len(chunk)
                if written > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"upload exceeds {max_bytes // (1024 * 1024)} MB limit",
                    )
                staged.write(chunk)
            staged.seek(0)
            with _project_mutation(slug, user):
                # The default uploads folder is the project's mapped uploads
                # location (layout map, prune C4). An explicit dir is a literal
                # container-relative folder (prune #138) - reserved names carry
                # no routing meaning. Returned paths are container-relative so
                # chat markdown and previews mean the same real file.
                project = visible_project(slug, user)
                try:
                    layout = layout_map.project_layout(db(), project)
                except container_registry.ContainerBoundaryError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                root = layout.container_root
                rel_dir = (
                    layout.rel_paths["uploads"] if folder == "uploads" else folder
                )
                try:
                    target = fsapi.resolve_in_project(root, f"{rel_dir}/{name}")
                except fsapi.FsError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                try:
                    target.parent.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise HTTPException(
                        status_code=400,
                        detail=f"cannot create upload directory: {exc.strerror}",
                    ) from exc
                # Exclusive creation de-dupes same-name concurrent uploads safely
                # instead of racing between exists() and write_bytes().
                stem, suffix, index = target.stem, target.suffix, 0
                while True:
                    candidate = (
                        target
                        if index == 0
                        else target.parent / f"{stem}-{index}{suffix}"
                    )
                    try:
                        with candidate.open("xb") as output:
                            shutil.copyfileobj(staged, output, 1024 * 1024)
                        target = candidate
                        break
                    except FileExistsError:
                        index += 1
                        staged.seek(0)
                    except OSError as exc:
                        candidate.unlink(missing_ok=True)
                        raise HTTPException(
                            status_code=400,
                            detail=f"cannot write upload: {exc.strerror}",
                        ) from exc
                rel = f"{rel_dir}/{target.name}"
                _audit_fs(user, "file.upload", slug, rel)
        return {"path": rel, "name": target.name}

    # ── Image-generation provider settings ────────────────────────────────

    def _resolve_image_gen() -> dict[str, Any]:
        return media_settings.resolve_image_gen(db())

    def _resolve_higgsfield_settings() -> dict[str, Any]:
        return media_settings.resolve_higgsfield_settings(db())

    @app.get("/api/settings/permissions")
    def get_permission_settings(user: dict[str, Any] = Depends(current_user)):
        """Auto-approve toggle: when on, agent permission prompts are approved
        automatically (no cards). Default OFF; trusted owners may opt in."""
        return {
            "auto_approve": app_settings.get_setting(
                db(), "auto_approve_permissions", "0"
            )
            == "1"
        }

    @app.put("/api/settings/permissions")
    def set_permission_settings(
        payload: dict[str, Any], user: dict[str, Any] = Depends(current_user)
    ):
        # Strict bool (S12): bool("false") is True, so a stringly-typed client
        # would silently turn auto-approve ON. Reject non-booleans instead.
        on = payload.get("auto_approve")
        if not isinstance(on, bool):
            raise HTTPException(
                status_code=422, detail="auto_approve must be true or false"
            )
        app_settings.set_setting(db(), "auto_approve_permissions", "1" if on else "0")
        return {"auto_approve": on}

    @app.get("/api/settings/runs")
    def get_run_settings(user: dict[str, Any] = Depends(current_user)):
        """Turn quota (T5): the per-turn run timeout as a first-class in-app
        setting, plus the (config-only) automatic continuation limit."""
        cfg = app.state.config
        return {
            "run_timeout_seconds": app_settings.get_run_timeout_seconds(db(), cfg),
            "default_run_timeout_seconds": int(cfg.get("run_timeout_seconds") or 900),
            "min_seconds": app_settings.RUN_TIMEOUT_MIN_SECONDS,
            "max_seconds": app_settings.RUN_TIMEOUT_MAX_SECONDS,
            "continuation_limit": app_settings.get_continuation_limit(cfg),
        }

    @app.put("/api/settings/runs")
    def set_run_settings(
        payload: dict[str, Any], user: dict[str, Any] = Depends(current_user)
    ):
        try:
            value = app_settings.set_run_timeout_seconds(
                db(), int(payload.get("run_timeout_seconds"))
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400, detail=str(exc) or "invalid run_timeout_seconds"
            ) from exc
        return {
            "run_timeout_seconds": value,
            "continuation_limit": app_settings.get_continuation_limit(app.state.config),
        }

    @app.get("/api/settings/satpam")
    def get_satpam_settings(user: dict[str, Any] = Depends(current_user)):
        """Satpam supervision thresholds (slice 12, T10): N consecutive
        no-progress continuation turns before it acts, and the sweep cadence."""
        current = app_settings.get_satpam_settings(db())
        return {
            **current,
            "default_stall_turns": app_settings.SATPAM_STALL_TURNS_DEFAULT,
            "min_stall_turns": app_settings.SATPAM_STALL_TURNS_MIN,
            "max_stall_turns": app_settings.SATPAM_STALL_TURNS_MAX,
            "default_check_seconds": app_settings.SATPAM_CHECK_SECONDS_DEFAULT,
            "min_check_seconds": app_settings.SATPAM_CHECK_SECONDS_MIN,
            "max_check_seconds": app_settings.SATPAM_CHECK_SECONDS_MAX,
        }

    @app.put("/api/settings/satpam")
    def set_satpam_settings(
        payload: dict[str, Any], user: dict[str, Any] = Depends(current_user)
    ):
        try:
            return app_settings.set_satpam_settings(
                db(),
                int(payload.get("stall_turns")),
                int(payload.get("check_seconds")),
            )
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=400, detail=str(exc) or "invalid satpam settings"
            ) from exc

    @app.get("/api/settings/collaboration")
    def get_collaboration_settings(user: dict[str, Any] = Depends(current_user)):
        return app_settings.get_collaboration_settings(db())

    @app.put("/api/settings/collaboration")
    def set_collaboration_settings(
        payload: dict[str, Any], user: dict[str, Any] = Depends(current_user)
    ):
        try:
            return app_settings.set_collaboration_settings(
                db(),
                int(payload.get("brainstorm_agents", 3)),
                int(payload.get("debate_rounds", 2)),
            )
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400, detail="invalid collaboration settings"
            )

    @app.get("/api/settings/image-gen")
    def get_image_gen_settings(user: dict[str, Any] = Depends(current_user)):
        """The saved image-gen config + provider metadata + codex readiness."""
        cfg = _resolve_image_gen()
        key = cfg.get("apiKey")
        spec = image_providers.get_provider(cfg["provider"])
        readiness = image_providers.readiness_snapshot(
            codex=spec.kind in ("auto", "codex"),
            higgsfield_cli=spec.kind in ("auto", "higgsfield"),
        )
        return {
            "provider": cfg["provider"],
            "model": cfg.get("model"),
            "baseUrl": cfg.get("baseUrl"),
            "hasApiKey": bool(key),
            "providers": image_providers.provider_list(),
            "defaultProvider": image_providers.DEFAULT_PROVIDER,
            "codexReady": readiness["codex"],
            "higgsfieldReady": readiness["higgsfield"],
            # Set when the stored row names a retired provider: the card says so
            # instead of silently showing the fallback as if it were the choice.
            "providerNote": media_settings.unavailable_provider_note(
                app_settings.get_json(db(), app_settings.IMAGE_GEN_KEY),
                image_providers.IMAGE_PROVIDER_IDS,
                image_providers.DEFAULT_PROVIDER,
            ),
        }

    @app.put("/api/settings/image-gen")
    def put_image_gen_settings(
        payload: dict[str, Any] | None = None,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Save the image-gen provider/model/key/baseUrl. An empty apiKey keeps the
        existing key (so a UI round-trip never erases it) - except on a provider
        switch, where the old provider's key is dropped (S8)."""
        payload = payload or {}
        provider_id = payload.get("provider")
        if provider_id is not None and not isinstance(provider_id, str):
            raise HTTPException(status_code=422, detail="provider must be a string")
        if provider_id and provider_id not in image_providers.IMAGE_PROVIDER_IDS:
            raise HTTPException(
                status_code=400, detail=f"unknown provider: {provider_id}"
            )
        for field in ("apiKey", "model", "baseUrl"):
            value = payload.get(field)
            if value is not None and not isinstance(value, str):
                raise HTTPException(
                    status_code=422, detail=f"{field} must be a string or null"
                )
        current = app_settings.get_json(db(), app_settings.IMAGE_GEN_KEY) or {}
        effective_provider = (
            provider_id or current.get("provider") or image_providers.DEFAULT_PROVIDER
        )
        spec = image_providers.get_provider(effective_provider)
        provider_changed = bool(provider_id and provider_id != current.get("provider"))
        key = payload.get("apiKey")
        if key in (None, ""):
            # Preserve the existing key on empty submit - but never carry one
            # provider's credentials over to a different provider (S8).
            key = None if provider_changed else current.get("apiKey")
        if "model" in payload:
            model = payload.get("model") or None
        else:
            model = None if provider_changed else current.get("model")
        if "baseUrl" in payload:
            base_url = payload.get("baseUrl") or spec.default_base_url or None
        elif provider_changed:
            base_url = spec.default_base_url or None
        else:
            base_url = current.get("baseUrl") or spec.default_base_url or None
        cfg = {
            "provider": effective_provider,
            "model": model,
            "baseUrl": base_url,
            "apiKey": key,
        }
        app_settings.set_json(db(), app_settings.IMAGE_GEN_KEY, cfg)
        auth_health.invalidate()  # Home Connections card re-checks on its next poll
        _audit(
            user,
            "settings.image_gen",
            "settings",
            "image_gen",
            {
                "provider": cfg["provider"],
                "model": cfg["model"],
                "baseUrl": cfg["baseUrl"],
                "key_set": bool(cfg["apiKey"]),
            },
        )
        return {
            "ok": True,
            "provider": cfg["provider"],
            "model": cfg["model"],
            "hasApiKey": bool(cfg["apiKey"]),
        }

    @app.post("/api/settings/image-gen/test")
    def test_image_gen(
        payload: dict[str, Any] | None = None,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Test a provider. Codex → OAuth login status; openai-compatible → endpoint probe.
        Uses the submitted key/baseUrl directly (no save needed)."""
        payload = payload or {}
        provider_id = payload.get("provider") or image_providers.DEFAULT_PROVIDER
        if provider_id not in image_providers.IMAGE_PROVIDER_IDS:
            raise HTTPException(
                status_code=400, detail=f"unknown provider: {provider_id}"
            )
        current = app_settings.get_json(db(), app_settings.IMAGE_GEN_KEY) or {}
        key = payload.get("apiKey") or current.get("apiKey")
        result = image_providers.test_connection(
            provider_id, key, base_url=payload.get("baseUrl")
        )
        ok = bool(result.get("ok", result.get("ready", False)))
        status = "ok" if ok else "fail"
        _audit(
            user,
            "settings.image_gen.test",
            "settings",
            "image_gen",
            {
                "provider": provider_id,
                "status": status,
            },
        )
        return result

    # ── Video-generation provider settings (sibling of image-gen) ─────────
    #
    # Same shape, same base-URL semantics, separate app_settings row so saving
    # video can never disturb a working image configuration.

    @app.get("/api/settings/video-gen")
    def get_video_gen_settings(user: dict[str, Any] = Depends(current_user)):
        """The saved video-gen config + provider metadata (never the key itself)."""
        cfg = media_settings.resolve_video_gen(db())
        spec = video_providers.get_provider(cfg["provider"])
        return {
            "provider": cfg["provider"],
            "model": cfg.get("model"),
            "baseUrl": cfg.get("baseUrl") or spec.default_base_url or None,
            "hasApiKey": bool(cfg.get("apiKey")),
            "providers": video_providers.provider_list(),
            "defaultProvider": video_providers.DEFAULT_PROVIDER,
            "providerNote": media_settings.unavailable_provider_note(
                app_settings.get_json(db(), app_settings.VIDEO_GEN_KEY),
                video_providers.VIDEO_PROVIDER_IDS,
                video_providers.DEFAULT_PROVIDER,
            ),
        }

    @app.put("/api/settings/video-gen")
    def put_video_gen_settings(
        payload: dict[str, Any] | None = None,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Save the video-gen provider/model/key/baseUrl. An empty apiKey keeps the
        existing key (so a UI round-trip never erases it) - except on a provider
        switch, where the old provider's key is dropped (S8)."""
        payload = payload or {}
        provider_id = payload.get("provider")
        if provider_id is not None and not isinstance(provider_id, str):
            raise HTTPException(status_code=422, detail="provider must be a string")
        if provider_id and provider_id not in video_providers.VIDEO_PROVIDER_IDS:
            raise HTTPException(
                status_code=400, detail=f"unknown provider: {provider_id}"
            )
        for field in ("apiKey", "model", "baseUrl"):
            value = payload.get(field)
            if value is not None and not isinstance(value, str):
                raise HTTPException(
                    status_code=422, detail=f"{field} must be a string or null"
                )
        current = app_settings.get_json(db(), app_settings.VIDEO_GEN_KEY) or {}
        effective_provider = (
            provider_id or current.get("provider") or video_providers.DEFAULT_PROVIDER
        )
        spec = video_providers.get_provider(effective_provider)
        provider_changed = bool(provider_id and provider_id != current.get("provider"))
        key = payload.get("apiKey")
        if key in (None, ""):
            # Preserve the existing key on empty submit - but never carry one
            # provider's credentials over to a different provider (S8).
            key = None if provider_changed else current.get("apiKey")
        if "model" in payload:
            model = payload.get("model") or None
        else:
            model = None if provider_changed else current.get("model")
        if "baseUrl" in payload:
            base_url = payload.get("baseUrl") or spec.default_base_url or None
        elif provider_changed:
            base_url = spec.default_base_url or None
        else:
            base_url = current.get("baseUrl") or spec.default_base_url or None
        cfg = {
            "provider": effective_provider,
            "model": model,
            "baseUrl": base_url,
            "apiKey": key,
        }
        app_settings.set_json(db(), app_settings.VIDEO_GEN_KEY, cfg)
        auth_health.invalidate()  # Home Connections card re-checks on its next poll
        _audit(
            user,
            "settings.video_gen",
            "settings",
            "video_gen",
            {
                "provider": cfg["provider"],
                "model": cfg["model"],
                "baseUrl": cfg["baseUrl"],
                "key_set": bool(cfg["apiKey"]),
            },
        )
        return {
            "ok": True,
            "provider": cfg["provider"],
            "model": cfg["model"],
            "hasApiKey": bool(cfg["apiKey"]),
        }

    @app.post("/api/settings/video-gen/test")
    def test_video_gen(
        payload: dict[str, Any] | None = None,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Probe the configured video endpoint. Uses the submitted key/baseUrl
        directly (no save needed)."""
        payload = payload or {}
        provider_id = payload.get("provider") or video_providers.DEFAULT_PROVIDER
        if provider_id not in video_providers.VIDEO_PROVIDER_IDS:
            raise HTTPException(
                status_code=400, detail=f"unknown provider: {provider_id}"
            )
        current = app_settings.get_json(db(), app_settings.VIDEO_GEN_KEY) or {}
        key = payload.get("apiKey") or current.get("apiKey")
        base_url = payload.get("baseUrl") or current.get("baseUrl")
        result = video_providers.test_connection(provider_id, key, base_url=base_url)
        _audit(
            user,
            "settings.video_gen.test",
            "settings",
            "video_gen",
            {
                "provider": provider_id,
                "status": "ok" if result.get("ok") else "fail",
            },
        )
        return result

    @app.get("/api/settings/higgsfield")
    def get_higgsfield_settings(user: dict[str, Any] = Depends(current_user)):
        readiness = image_providers.readiness_snapshot(
            higgsfield_cli=True,
        )
        return {
            "settings": _resolve_higgsfield_settings(),
            "status": readiness["higgsfield"],
        }

    @app.put("/api/settings/higgsfield")
    def put_higgsfield_settings(
        payload: dict[str, Any] | None = None,
        user: dict[str, Any] = Depends(current_user),
    ):
        payload = payload or {}
        current = _resolve_higgsfield_settings()
        image_policy = payload.get("imagePolicy") or current["imagePolicy"]
        if image_policy not in {"zero-credit-only", "ask-before-credits"}:
            raise HTTPException(status_code=400, detail="invalid image policy")
        image_model = payload.get("imageModel")
        # Strict type (S12): a non-string model used to explode on .strip() (500).
        if image_model is not None and not isinstance(image_model, str):
            raise HTTPException(
                status_code=422, detail="imageModel must be a string or null"
            )
        cfg = {
            "imagePolicy": image_policy,
            "imageModel": (
                image_model
                or current["imageModel"]
                or higgsfield.DEFAULT_IMAGE_MODEL
            ).strip(),
        }
        app_settings.set_json(db(), app_settings.HIGGSFIELD_KEY, cfg)
        auth_health.invalidate()  # Home Connections card re-checks on its next poll
        _audit(
            user,
            "settings.higgsfield",
            "settings",
            "higgsfield",
            {"imagePolicy": cfg["imagePolicy"]},
        )
        return {"ok": True, "settings": cfg, "status": higgsfield.status()}

    @app.post("/api/settings/higgsfield/test")
    def test_higgsfield_settings(user: dict[str, Any] = Depends(current_user)):
        result = higgsfield.status()
        _audit(
            user,
            "settings.higgsfield.test",
            "settings",
            "higgsfield",
            {
                "status": "ok" if result.get("ready") else "fail",
            },
        )
        return result

    @app.get("/api/projects/{slug}/artifacts")
    def list_artifacts(
        slug: str,
        since_minutes: int = 1440,
        user: dict[str, Any] = Depends(current_user),
    ):
        """Typed artifacts recently produced in a project (design/app/page/doc/file) so
        the iterate stage can show a universal Result. since_minutes bounds the window."""
        p = visible_project(slug, user)
        if not p.get("path"):
            return {"artifacts": []}
        start = time.time() - max(1, since_minutes) * 60
        try:
            layout = layout_map.project_layout(db(), p)
        except container_registry.ContainerBoundaryError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        # Container-relative record language (#139): container-rooted scan
        # through the layout map, covering an artifacts area outside Ops too.
        items = scan_project_artifacts(
            layout.container_root,
            start,
            artifacts_rel=layout.rel_paths["artifacts"],
            deliverable_rels=layout.deliverable_dir_rels(),
        )
        return {
            "artifacts": file_targets.add_artifact_targets(
                db(),
                p,
                items,
            )
        }

    @app.get("/api/sessions/{session_id}/artifacts")
    def session_artifacts(
        session_id: int, user: dict[str, Any] = Depends(current_user)
    ):
        """Artifacts produced BY this session's runs (accumulated) — scopes the iterate
        Result to the iteration's own output instead of the whole project."""
        session = session_for_user(session_id, user)
        row = (
            db()
            .execute(
                "SELECT produced_artifacts FROM sessions WHERE id = ?", (session_id,)
            )
            .fetchone()
        )
        items = json.loads((row["produced_artifacts"] if row else None) or "[]")
        if not session.get("project_id"):
            return {"artifacts": []}
        project = db().execute(
            "SELECT id, slug, path, path_identity FROM projects WHERE id = ?",
            (session["project_id"],),
        ).fetchone()
        if project is None:
            return {"artifacts": []}
        try:
            items = file_targets.add_artifact_targets(db(), project, items)
        except (
            container_registry.ContainerBoundaryError,
            file_targets.FileTargetError,
        ):
            items = []
        return {"artifacts": items}

    def _session_recorded_artifact(conn, session_id: int, stored_path: str) -> bool:
        """True when this session recorded a deliverable at ``stored_path``
        (container-relative record language, #139) in its produced artifacts
        or any message's output links."""

        def _has(raw: str | None) -> bool:
            try:
                items = json.loads(raw or "[]")
            except Exception:
                return False
            return any(
                isinstance(item, dict) and item.get("path") == stored_path
                for item in items
            )

        row = conn.execute(
            "SELECT produced_artifacts FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if row is not None and _has(row["produced_artifacts"]):
            return True
        return any(
            _has(m["output_links"])
            for m in conn.execute(
                "SELECT output_links FROM messages WHERE session_id = ? "
                "AND output_links != '[]'",
                (session_id,),
            ).fetchall()
        )

    @app.delete("/api/sessions/{session_id}/artifacts")
    def delete_session_artifact(
        session_id: int,
        path: str = "",
        target: str = "",
        user: dict[str, Any] = Depends(current_user),
    ):
        session = session_for_user(session_id, user)
        try:
            artifact_path = file_targets.normalize_relative_path(path)
        except file_targets.FileTargetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        resolved: file_targets.ResolvedFile | None = None
        stored_path = artifact_path
        if session.get("project_id"):
            p = (
                db()
                .execute(
                    "SELECT id, slug, path, path_identity FROM projects WHERE id = ?",
                    (session["project_id"],),
                )
                .fetchone()
            )
            if p:
                with _project_mutation(p["slug"], user):
                    try:
                        context = file_targets.target_context(db(), p)
                        if target:
                            locator = file_targets.parse_locator(target)
                        else:
                            if not artifact_path:
                                raise file_targets.FileTargetError(
                                    "artifact path is required"
                                )
                            locator = file_targets.add_artifact_target(
                                db(),
                                p,
                                {"path": artifact_path},
                                context=context,
                            )["target"]
                        resolved = file_targets.resolve_locator(
                            db(),
                            p,
                            locator,
                            context=context,
                        )
                        # Session artifacts speak container-relative paths
                        # (#139); resolve_locator already jails the path to
                        # the container.
                        container_root = context.container_root
                        stored_path = (
                            ""
                            if resolved.path == container_root
                            else resolved.path.relative_to(container_root).as_posix()
                        )
                        if not stored_path:
                            raise file_targets.FileTargetError(
                                "artifact path is required"
                            )
                        if artifact_path and artifact_path != stored_path:
                            raise file_targets.FileTargetError(
                                "artifact path does not match file target"
                            )
                        # Only a file this session actually recorded may be
                        # deleted through the artifact door (the guard that
                        # replaced the retired Ops-workspace boundary, #139).
                        if not _session_recorded_artifact(
                            db(), session_id, stored_path
                        ):
                            raise file_targets.FileTargetError(
                                "file is not a recorded session artifact"
                            )
                        fsapi.delete(resolved.root, resolved.locator.path)
                    except fsapi.FsError:
                        pass
                    except (
                        container_registry.ContainerBoundaryError,
                        file_targets.FileTargetError,
                    ) as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
                    _audit_fs(user, "artifact.delete", p["slug"], stored_path)
            if not stored_path:
                raise HTTPException(status_code=400, detail="artifact path is required")
            target_payload = resolved.locator.payload() if resolved is not None else None

            def retained(items: list[Any]) -> list[Any]:
                kept: list[Any] = []
                for item in items:
                    if not isinstance(item, dict):
                        kept.append(item)
                        continue
                    if item.get("path") == stored_path:
                        continue
                    raw_target = item.get("target")
                    if raw_target and target_payload is not None:
                        try:
                            if file_targets.parse_locator(raw_target) == resolved.locator:
                                continue
                        except file_targets.FileTargetError:
                            pass
                    kept.append(item)
                return kept

            update_produced_artifacts(db(), session_id, retained)
        for m in (
            db()
            .execute(
                "SELECT id, output_links FROM messages WHERE session_id = ? AND output_links != '[]'",
                (session_id,),
            )
            .fetchall()
        ):
            try:
                links = json.loads(m["output_links"] or "[]")
            except Exception:
                continue
            filtered = retained(links)
            if len(filtered) != len(links):
                db().execute(
                    "UPDATE messages SET output_links = ? WHERE id = ?",
                    (json.dumps(filtered), m["id"]),
                )
        for ev in (
            db()
            .execute(
                "SELECT id, payload FROM events WHERE session_id = ? AND payload LIKE ?",
                (session_id, f"%{stored_path}%"),
            )
            .fetchall()
        ):
            try:
                payload = json.loads(ev["payload"] or "{}")
            except Exception:
                continue
            links = payload.get("output_links")
            if not isinstance(links, list):
                continue
            filtered = retained(links)
            if len(filtered) != len(links):
                payload["output_links"] = filtered
                db().execute(
                    "UPDATE events SET payload = ? WHERE id = ?",
                    (json.dumps(payload), ev["id"]),
                )
        return {
            "ok": True,
            "path": stored_path,
            "target": target_payload,
        }

    # ── Run & preview a project app (managed dev server + proxy) ──────
    @app.get("/api/projects/{slug}/apps")
    def detect_apps(slug: str, user: dict[str, Any] = Depends(current_user)):
        """Scan the project for runnable apps so the user picks one instead of
        guessing the folder/command. Looks for package.json scripts, static
        index.html, Django/Python entry points (depth-limited, skips heavy dirs)."""
        root = _project_root(slug, user)
        SKIP = {
            "node_modules",
            ".git",
            ".venv",
            "venv",
            "dist",
            "build",
            ".next",
            "__pycache__",
            ".cache",
            "target",
            ".hermes",
            ".claude",
        }
        found: list[dict[str, Any]] = []

        def rel(p: Path) -> str:
            return "" if p == root else str(p.relative_to(root))

        def scan(d: Path, depth: int) -> None:
            if depth > 2 or len(found) >= 25:
                return
            try:
                entries = sorted(d.iterdir(), key=lambda c: c.name.lower())
            except OSError:
                return
            pkg = d / "package.json"
            if pkg.is_file():
                try:
                    import json as _json

                    scripts = (
                        _json.loads(pkg.read_text(encoding="utf-8", errors="ignore"))
                        or {}
                    ).get("scripts", {}) or {}
                except Exception:
                    scripts = {}
                script = next(
                    (s for s in ("dev", "start", "serve", "preview") if s in scripts),
                    None,
                )
                if script:
                    found.append(
                        {
                            "dir": rel(d),
                            "command": f"npm run {script}",
                            "kind": f"node · npm run {script}",
                        }
                    )
            # Suggested commands bind loopback on purpose: a broadly-bound dev
            # server is reachable by any LAN/tailnet device with NO auth (the
            # gated relay only protects its own port), while remote preview
            # works fine on loopback - the relay connects via 127.0.0.1.
            elif (d / "manage.py").is_file():
                # python3 first: many hosts (Debian/Ubuntu, Nix) ship only python3.
                found.append(
                    {
                        "dir": rel(d),
                        "command": "python3 manage.py runserver 127.0.0.1:$PORT",
                        "kind": "django",
                    }
                )
            elif (d / "app.py").is_file() or (d / "main.py").is_file():
                entry = "app.py" if (d / "app.py").is_file() else "main.py"
                found.append(
                    {"dir": rel(d), "command": f"python3 {entry}", "kind": "python"}
                )
            elif (d / "index.html").is_file():
                found.append(
                    {
                        "dir": rel(d),
                        "command": "python3 -m http.server $PORT --bind 127.0.0.1",
                        "kind": "static · index.html",
                    }
                )
            for c in entries:
                try:
                    if c.is_dir() and c.name not in SKIP and not c.name.startswith("."):
                        scan(c, depth + 1)
                except OSError:
                    pass

        scan(root, 0)
        return {"apps": found}

    @app.post("/api/projects/{slug}/app/start")
    async def app_start(
        slug: str,
        payload: AppStartRequest,
        user: dict[str, Any] = Depends(current_user),
    ):
        project = visible_project(slug, user)
        with container_registry.container_mutation_lock(db(), project):
            activity_lease = container_registry.acquire_container_activity_lease(
                db(),
                project,
            )
            try:
                root = _project_root(slug, user)
                cwd = root
                if payload.dir:
                    try:
                        cwd = fsapi.resolve_in_project(root, payload.dir)
                    except fsapi.FsError as exc:
                        raise HTTPException(status_code=400, detail=str(exc)) from exc
                    if not cwd.is_dir():
                        raise HTTPException(status_code=400, detail="folder not found")
            except BaseException:
                activity_lease.release()
                raise
        effect_lease = _LeaseGroup(activity=activity_lease)
        try:
            await app.state.app_manager.start(
                slug,
                str(cwd),
                payload.command,
                payload.port,
                effect_lease=effect_lease,
            )
        except apprunner.PortInUseError as exc:
            effect_lease.release()
            raise HTTPException(
                status_code=409,
                detail={
                    "state": "port_conflict",
                    "port": exc.port,
                    **refusals.refusal_detail("port_conflict", str(exc)),
                },
            ) from exc
        except apprunner.OutputBrokerUnavailable as exc:
            effect_lease.release()
            raise HTTPException(
                status_code=503,
                detail={
                    "state": "stopped",
                    "reason": "output_sink_unavailable",
                    "message": refusals.refusal_message(
                        "app_output_sink_unavailable", str(exc)
                    ),
                    "next_step": refusals.next_step(
                        "app_output_sink_unavailable"
                    ),
                },
            ) from exc
        except BaseException:
            effect_lease.release()
            raise
        # Preview relay: the app's own remote-reachable origin (best-effort; the
        # app still runs without it and localhost preview needs no relay).
        try:
            await app.state.preview_relays.start(slug)
        except OSError:
            logger.exception("preview relay start failed for %s", slug)
        # Provision the remote-preview subdomain in the background (best-effort; app
        # start never waits on / fails from Cloudflare). No-op if CF isn't configured.
        if cf_hostnames.configured(app.state.config):
            asyncio.create_task(
                cf_hostnames.provision(app.state.config, slug),
                name=f"cf-provision-{slug}",
            )
        _audit_fs(user, "app.start", slug, f"{payload.dir or '.'}: {payload.command}")
        return {"ok": True}

    @app.post("/api/projects/{slug}/app/stop")
    async def app_stop(slug: str, user: dict[str, Any] = Depends(current_user)):
        _project_root(slug, user)
        result = await app.state.app_manager.stop(slug)
        if not result.get("ok", True):
            raise HTTPException(
                status_code=409,
                detail={
                    "state": result.get("state") or "ownership_unknown",
                    "message": result.get("message")
                    or refusals.refusal_message(
                        "preview_ownership_unknown",
                        "Authenticated stop could not finish, so the prior "
                        "preview scope stays unresolved",
                    ),
                    "next_step": result.get("next_step")
                    or refusals.next_step("preview_ownership_unknown"),
                },
            )
        await app.state.preview_relays.stop(slug)
        if cf_hostnames.configured(app.state.config):
            asyncio.create_task(
                cf_hostnames.deprovision(app.state.config, slug),
                name=f"cf-deprovision-{slug}",
            )
        return {"ok": True}

    @app.get(
        "/api/projects/{slug}/app/status",
        response_model=AppStatusResponse,
        response_model_exclude_none=True,
    )
    async def app_status(slug: str, user: dict[str, Any] = Depends(current_user)):
        _project_root(slug, user)
        status = app.state.app_manager.status(slug)
        if status.get("state") in {
            "starting",
            "ready",
            "port_conflict",
            "ownership_unknown",
            "exited",
        }:
            relay_port = app.state.preview_relays.port(slug)
            if relay_port:
                status["preview_port"] = relay_port
        return status

    @app.api_route(
        "/api/appview/{slug}/{path:path}",
        methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    )
    async def app_view(
        slug: str,
        path: str,
        request: Request,
        user: dict[str, Any] = Depends(current_user),
    ):
        # Proxy to the project's running app. Proxima authenticates the inbound request,
        # then strips its session/auth headers before forwarding to project code.
        _project_root(slug, user)  # access check
        status = app.state.app_manager.status(slug)
        port = app.state.app_manager.preview_target(slug)
        if not port:
            raise HTTPException(
                status_code=503,
                detail={
                    "state": status.get("state", "stopped"),
                    "message": (
                        "Preview is unavailable until Proxima verifies a ready "
                        "managed endpoint."
                    ),
                },
            )
        try:
            body = await request.body()

            def verify_connection(
                target_port: int,
                client_port: int,
            ) -> bool:
                return app.state.app_manager.verify_preview_connection(
                    slug,
                    target_port,
                    client_port,
                )

            upstream_status, upstream_headers, content = await proxy_http_request(
                method=request.method,
                path="/" + quote(path, safe="/:@!$&'()*+,;=-._~%"),
                query_string=request.scope.get("query_string") or b"",
                headers=list(request.scope["headers"]),
                body=body,
                port=port,
                verify_connection=verify_connection,
            )
        except PreviewConnectionRejected:
            current = app.state.app_manager.status(slug)
            raise HTTPException(
                status_code=503,
                detail={
                    "state": current.get("state", "stopped"),
                    "message": (
                        "Preview is unavailable because endpoint ownership "
                        "changed before connection."
                    ),
                },
            ) from None
        except PreviewUpstreamError:
            raise HTTPException(
                status_code=502, detail="app not reachable yet"
            ) from None
        out = {
            key.decode("latin-1"): value.decode("latin-1")
            for key, value in upstream_headers
        }
        return Response(
            content=content,
            status_code=upstream_status,
            headers=out,
            media_type=out.get("content-type"),
        )

    @app.post("/api/projects/{slug}/fs/mkdir")
    def project_mkdir(
        slug: str,
        payload: FsPathRequest,
        root_side: Literal["virtual"] = "virtual",
        user: dict[str, Any] = Depends(current_user),
    ):
        _ = root_side  # mutations stay on the virtual/FileTarget path only
        with _project_mutation(slug, user):
            resolved = _resolved_file(
                slug,
                user,
                path=payload.path,
                target=payload.target or "",
            )
            try:
                fsapi.mkdir(resolved.root, resolved.locator.path)
            except fsapi.FsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            _audit_fs(user, "fs.mkdir", slug, resolved.locator.path)
            return {
                "ok": True,
                "path": payload.path,
                "target": resolved.locator.payload(),
            }

    @app.post("/api/projects/{slug}/fs/rename")
    def project_rename(
        slug: str,
        payload: FsRenameRequest,
        root_side: Literal["virtual"] = "virtual",
        user: dict[str, Any] = Depends(current_user),
    ):
        _ = root_side  # mutations stay on the virtual/FileTarget path only
        with _project_mutation(slug, user):
            source = _resolved_file(
                slug,
                user,
                path=payload.from_,
                target=payload.from_target or "",
            )
            destination = _resolved_file(
                slug,
                user,
                path=payload.to,
                target=payload.to_target or "",
            )
            if source.root != destination.root:
                raise HTTPException(
                    status_code=400,
                    detail="cannot move a file across Container Area boundaries",
                )
            try:
                fsapi.rename(
                    source.root,
                    source.locator.path,
                    destination.locator.path,
                )
            except fsapi.FsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            _audit_fs(
                user,
                "fs.rename",
                slug,
                f"{source.locator.path} -> {destination.locator.path}",
            )
        return {"ok": True}

    @app.delete("/api/projects/{slug}/fs")
    def project_delete(
        slug: str,
        path: str = "",
        target: str = "",
        root_side: Literal["virtual"] = "virtual",
        user: dict[str, Any] = Depends(current_user),
    ):
        _ = root_side  # mutations stay on the virtual/FileTarget path only
        with _project_mutation(slug, user):
            resolved = _resolved_file(slug, user, path=path, target=target)
            try:
                fsapi.delete(resolved.root, resolved.locator.path)
            except fsapi.FsError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            _audit_fs(user, "fs.delete", slug, resolved.locator.path)
            return {
                "ok": True,
                "path": path or resolved.locator.path,
                "target": resolved.locator.payload(),
            }

    @app.get("/api/projects/{slug}/raw")
    def project_raw(
        slug: str,
        path: str = "",
        target: str = "",
        user: dict[str, Any] = Depends(current_user),
    ):
        resolved = _resolved_file(slug, user, path=path, target=target)
        if not resolved.path.is_file():
            raise HTTPException(status_code=404, detail="not a file")
        return FileResponse(str(resolved.path), filename=resolved.path.name)

    @app.get("/api/target-preview/{slug}/{area_kind}/{area_id}/{file_path:path}")
    def project_target_preview(
        slug: str,
        area_kind: str,
        area_id: str,
        file_path: str,
        request: Request,
        user: dict[str, Any] = Depends(current_user),
    ):
        if area_kind == "container":
            if area_id != "root":
                raise HTTPException(
                    status_code=400,
                    detail="Container preview target must use root",
                )
            parsed_area_id: int | None = None
        elif area_kind in ("ops", "code"):
            try:
                parsed_area_id = int(area_id)
            except ValueError as exc:
                raise HTTPException(
                    status_code=400,
                    detail="preview Area id is invalid",
                ) from exc
        else:
            raise HTTPException(status_code=400, detail="preview Area kind is invalid")
        target = {
            "project": slug,
            "area": {"kind": area_kind, "id": parsed_area_id},
            "path": file_path,
        }
        project = visible_project(slug, user)
        resolved = _resolved_file(
            slug,
            user,
            target=target,
            project=project,
        )
        if not resolved.path.is_file():
            raise HTTPException(status_code=404, detail="not a file")
        media_type = preview_media_type(resolved.path)
        active = False
        if request.query_params.get("__proxima_mode") == "active":
            # Scripts only run where the owner accepted the consent screen for
            # exactly this Area and this viewer. Unknown state means passive,
            # and a stale URL fails closed instead of silently downgrading.
            if not is_html_preview_media_type(media_type):
                raise HTTPException(
                    status_code=400,
                    detail="active mode is available only for HTML previews",
                )
            active = app.state.file_preview_consent.granted(
                owner_session=_owner_session(request),
                area=PreviewArea.from_locator(
                    int(project["id"]),
                    resolved.locator,
                ),
                preview_session=request.query_params.get(
                    "__proxima_preview_session",
                    "",
                ),
            )
            if not active:
                raise HTTPException(
                    status_code=403,
                    detail="active file preview consent is unavailable",
                )
        headers = preview_headers(media_type, active=active)
        if is_active_preview_media_type(media_type) and not (
            is_html_preview_media_type(media_type)
        ):
            # SVG/XML can script when a browser renders them: hand them over as
            # a download instead of an inline document.
            return FileResponse(
                str(resolved.path),
                filename=resolved.path.name,
                content_disposition_type="attachment",
                media_type=media_type,
                headers=headers,
            )
        return FileResponse(
            str(resolved.path),
            media_type=media_type,
            headers=headers,
        )

    @app.post("/api/projects/{slug}/preview-mode")
    def project_preview_mode(
        slug: str,
        request: Request,
        payload: PreviewModeRequest,
        target: str = Query(min_length=1),
        user: dict[str, Any] = Depends(current_user),
    ):
        owner_session = _owner_session(request, bearer_only=True)
        project = visible_project(slug, user)
        resolved = _resolved_file(
            slug,
            user,
            target=target,
            project=project,
        )
        if not resolved.path.is_file():
            raise HTTPException(status_code=404, detail="not a file")
        if not is_html_preview_media_type(preview_media_type(resolved.path)):
            raise HTTPException(
                status_code=400,
                detail="active mode is available only for HTML previews",
            )
        area = PreviewArea.from_locator(
            int(project["id"]),
            resolved.locator,
        )
        consent = app.state.file_preview_consent
        scope = {
            "owner_session": owner_session,
            "area": area,
            "preview_session": payload.preview_session,
        }
        if payload.active:
            consent.grant(**scope)
        else:
            consent.revoke(**scope)
        _audit(
            user,
            (
                "file.preview.active.enabled"
                if payload.active
                else "file.preview.active.disabled"
            ),
            "project",
            slug,
            {
                "area_kind": area.kind,
                "area_id": area.area_id,
            },
        )
        return {"active": payload.active}

    @app.get("/api/preview/{slug}/{file_path:path}")
    def project_preview(
        slug: str,
        file_path: str,
        request: Request,
        user: dict[str, Any] = Depends(current_user),
    ):
        if "target" in request.query_params:
            raise HTTPException(
                status_code=400,
                detail="legacy preview does not accept file targets",
            )
        # Serve a project file inline for live preview (rendering a built site in an
        # <iframe>). Auth via the HttpOnly proxima_session cookie, sent same-origin on
        # the iframe navigation - no token in the URL. Path-jailed. Path-only previews
        # are always passive; active mode needs a canonical target (/api/target-preview).
        resolved = _resolved_file(
            slug,
            user,
            path=file_path,
        )
        if not resolved.path.is_file():
            raise HTTPException(status_code=404, detail="not a file")
        media_type = preview_media_type(resolved.path)
        headers = preview_headers(media_type)
        if is_active_preview_media_type(media_type) and not (
            is_html_preview_media_type(media_type)
        ):
            return FileResponse(
                str(resolved.path),
                filename=resolved.path.name,
                content_disposition_type="attachment",
                media_type=media_type,
                headers=headers,
            )
        return FileResponse(
            str(resolved.path),
            media_type=media_type,
            headers=headers,
        )
