"""Run worker for the Proxima API.

RunWorker executes agent runs (over ACP), advances autonomous goal loops and
workflow jobs, and finalizes/cancels runs. Self-contained — it reaches shared
state via app.state (config, worker_db, db_lock, hub, acp_manager), not via
create_app closures. EventHub (event_hub.py), goal-loop helpers (goal_loop.py),
artifact scanning (artifacts.py), reaper/watchdog logic (run_reaper.py),
post-run summary/logging helpers (run_summaries.py), and goal/job advancement
(run_advancers.py) were extracted into their own modules.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import time
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from .runner_specs import runner_spec
from .acp import format_rpc_error
from .commands import MASTERPLAN_RUN_KIND, MASTERPLAN_SKILL_ID
from . import wiki_memory
from . import app_settings
from . import file_targets
from . import layout_map
from . import master_runtime
from . import state
from . import turn_restore
from .artifacts import scan_project_artifacts
from .container_registry import (
    acquire_container_activity_lease,
    container_mutation_lock,
    container_root,
    ops_root,
)
from .message_reviews import parse_review_output, review_payload
from .master_tool_broker import (
    MASTER_TOOL_RESULT_BYTES,
    master_dynamic_tools,
)
from .master_runtime import master_parallel_limit
from .prompt_collaborations import (
    build_brainstorm_synthesis_prompt,
    build_debate_followup_prompt,
    build_debate_rebuttal_prompt,
    build_debate_synthesis_prompt,
    collaboration_card_payload,
    debate_round_role,
    final_header,
    format_final,
    loads_list,
    strip_runner_preamble,
)
from . import graph as graph_mod
from . import workflows as wf
from . import master_focus
from .graph_advancers import GraphAdvancers  # pyright: ignore[reportMissingImports]
from .envelope import Envelope, render_envelope
from .graph_executor import GRAPH_NODE_RUN_KIND, SCRIPT_NODE_RUN_KIND, GraphExecutor  # pyright: ignore[reportMissingImports]
from .script_runner import ScriptRunner  # pyright: ignore[reportMissingImports]
from .run_reaper import RunReaper
from .satpam import Satpam
from .run_summaries import RunSummaries
from .run_advancers import RunAdvancers
from .run_prompting import RunPrompting, extract_vision_images
from .run_outputs import RunOutputs
from .run_drafts import RunDrafts


def _as_int(value: Any) -> int:
    """Convert trusted config/SQLite identifiers with an explicit failure boundary."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"expected integer-compatible value, got {value!r}") from exc


_REQUIRED_SKILL_RE = re.compile(r"Required skill:\s*`([^`]+)`")


def required_skills_for_session(db: Any, session_id: int) -> tuple[str, ...]:
    """Bundled skills that must stay active for every turn of this session.

    Masterplan is multi-turn: the /masterplan turn is kind='masterplan' but its
    clarification/review follow-ups arrive as ordinary kind='chat' runs. Keying on
    the session having any masterplan run keeps the bundled skill active across
    those follow-ups, so an opted-out profile's temporary symlink is not pruned
    mid-methodology.
    """
    started_masterplan = bool(
        db.execute(
            "SELECT 1 FROM runs WHERE session_id = ? AND kind = ? LIMIT 1",
            (session_id, MASTERPLAN_RUN_KIND),
        ).fetchone()
    )
    return (MASTERPLAN_SKILL_ID,) if started_masterplan else ()


def required_skills_for_run(
    db: Any, session_id: int, run: dict[str, Any] | None = None
) -> tuple[str, ...]:
    """Session-sticky skills plus any Required skill declared on this run's prompt.

    Skill slash commands (and /masterplan) embed Required skill: `id` so an
    opted-out profile still activates the methodology for that agent turn.
    """
    skills = list(required_skills_for_session(db, session_id))
    prompt = ""
    if isinstance(run, dict):
        prompt = str(run.get("prompt") or "")
    match = _REQUIRED_SKILL_RE.search(prompt)
    if match:
        sid = match.group(1).strip()
        if sid and sid not in skills:
            skills.append(sid)
    return tuple(skills)


def _json_array(value: Any) -> list[Any]:
    """Decode one SQLite JSON-array column at an explicit failure boundary."""
    try:
        decoded = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("expected a JSON array") from exc
    if not isinstance(decoded, list):
        raise ValueError("expected a JSON array")
    return decoded


class RunWorker:
    def __init__(self, app: FastAPI):
        self.app = app
        self.reaper = RunReaper(app, self._fail_interrupted)
        # Slice 12 (T10): the reaper's sibling. The reaper owns dead runs; the
        # satpam watches alive-but-unproductive ones on the same loop cadence.
        self.satpam = Satpam(app)
        self.summaries = RunSummaries(app)
        self.advancers = RunAdvancers(app)
        self.graph_executor = GraphExecutor(app)
        self.graph_advancers = GraphAdvancers(app, self.graph_executor)
        self.script_runner = ScriptRunner(app, self)
        self.prompting = RunPrompting(app)
        self.outputs = RunOutputs(app)
        self.drafts = RunDrafts(app)
        self.task: asyncio.Task | None = None
        self.active_runs: dict[int, tuple] = {}
        self.run_tasks: dict[int, asyncio.Task] = {}
        self.stop_event = asyncio.Event()
        self._loop: asyncio.AbstractEventLoop | None = None

    def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.task = asyncio.create_task(self.loop())

    async def stop(self) -> None:
        self.stop_event.set()
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task
        for task in list(self.run_tasks.values()):
            task.cancel()
        if self.run_tasks:
            await asyncio.gather(*self.run_tasks.values(), return_exceptions=True)
            self.run_tasks.clear()

    def _collect_finished_run_tasks(self) -> None:
        for run_id, task in list(self.run_tasks.items()):
            if not task.done():
                continue
            self.run_tasks.pop(run_id, None)
            try:
                task.result()
            except asyncio.CancelledError as _exc:
                pass
            except Exception as exc:
                logging.getLogger("proxima.worker").exception(
                    "run task %s crashed: %s", run_id, exc
                )

    async def loop(self) -> None:
        cfg = self.app.state.config
        poll = max(0.05, _as_int(cfg.get("run_worker_poll_interval_ms", 250)) / 1000)
        concurrency = max(1, _as_int(cfg.get("run_worker_concurrency") or 1))
        stale_seconds = _as_int(cfg.get("run_stale_seconds") or 60)
        reap_every = max(5.0, stale_seconds / 2)
        last_reap = 0.0
        while not self.stop_event.is_set():
            try:
                self._collect_finished_run_tasks()
                now = time.monotonic()
                if now - last_reap >= reap_every:
                    last_reap = now
                    self.reap_stale_runs(stale_seconds)
                    self.reap_orphaned_jobs()
                self.satpam.maybe_tick(now)
                claimed = False
                while len(self.run_tasks) < concurrency:
                    run = self.claim_run()
                    if not run:
                        break
                    run_id = _as_int(run["id"])
                    task = asyncio.create_task(
                        self.execute_run(run),
                        name=f"proxima-run-{run_id}",
                    )
                    self.run_tasks[run_id] = task
                    claimed = True
                if not claimed:
                    await asyncio.sleep(poll)
                else:
                    await asyncio.sleep(0)
            except asyncio.CancelledError as _exc:
                raise
            except Exception as exc:
                print(f"run worker error: {exc}", flush=True)
                await asyncio.sleep(poll)

    def claim_run(self) -> dict[str, Any] | None:
        db = self.app.state.worker_db
        stale_seconds = _as_int(
            getattr(self.app.state, "config", {}).get("run_stale_seconds") or 60
        )
        self.reap_stale_run_blockers(stale_seconds)
        with self.app.state.db_lock:
            db.execute("BEGIN IMMEDIATE")
            try:
                # Per-session serialization: normal chat runs must not overlap.
                # Prompt collaboration children are the exception: their parent
                # stays running while child agent runs fan out behind it.
                row = db.execute(
                    """
                    SELECT * FROM runs r WHERE r.status = 'queued'
                      AND (
                        (r.kind LIKE 'collab_%'
                         AND NOT EXISTS (
                           SELECT 1 FROM runs rr
                           WHERE rr.session_id = r.session_id
                             AND rr.status = 'running'
                             AND rr.kind NOT LIKE 'collab_%'
                         ))
                        OR
                        (r.kind NOT LIKE 'collab_%'
                         AND NOT EXISTS (
                           SELECT 1 FROM runs rr
                           WHERE rr.session_id = r.session_id
                             AND rr.status = 'running'
                         ))
                      )
                      AND (
                        NOT EXISTS (
                          SELECT 1 FROM sessions master_session
                          JOIN jobs master_job
                            ON master_job.id = master_session.job_id
                          WHERE master_session.id = r.session_id
                            AND master_job.origin_master_session_id IS NOT NULL
                        )
                        OR (
                          SELECT COUNT(*) FROM runs master_run
                          JOIN sessions master_run_session
                            ON master_run_session.id = master_run.session_id
                          JOIN jobs master_run_job
                            ON master_run_job.id = master_run_session.job_id
                          WHERE master_run.status = 'running'
                            AND master_run_job.origin_master_session_id IS NOT NULL
                            AND master_run_job.origin_master_session_id = (
                              SELECT capacity_job.origin_master_session_id
                              FROM sessions capacity_session
                              JOIN jobs capacity_job
                                ON capacity_job.id =
                                   capacity_session.job_id
                              WHERE capacity_session.id = r.session_id
                            )
                        ) < ?
                      )
                      AND (
                        NOT EXISTS (
                          SELECT 1 FROM sessions scoped_session
                          JOIN jobs scoped_job
                            ON scoped_job.id = scoped_session.job_id
                          WHERE scoped_session.id = r.session_id
                            AND scoped_job.origin_master_session_id IS NOT NULL
                        )
                        OR EXISTS (
                          SELECT 1 FROM sessions scoped_session
                          JOIN jobs scoped_job
                            ON scoped_job.id = scoped_session.job_id
                          JOIN sessions origin
                            ON origin.id =
                               scoped_job.origin_master_session_id
                          JOIN projects container
                            ON container.id = scoped_job.project_id
                          JOIN project_areas area
                            ON area.id = scoped_job.target_area_id
                          JOIN profiles task_profile
                            ON task_profile.id = scoped_session.profile_id
                          WHERE scoped_session.id = r.session_id
                            AND scoped_job.status IN ('queued', 'running')
                            AND origin.mode = 'master'
                            AND origin.project_id IS NULL
                            AND origin.owner_user_id = scoped_job.created_by
                            AND container.owner_user_id =
                                scoped_job.created_by
                            AND container.archived_at IS NULL
                            AND area.project_id = scoped_job.project_id
                            AND area.source != 'excluded'
                            AND scoped_session.owner_user_id =
                                scoped_job.created_by
                            AND scoped_session.project_id =
                                scoped_job.project_id
                            AND scoped_session.job_id = scoped_job.id
                            AND task_profile.user_id =
                                scoped_job.created_by
                            AND COALESCE(task_profile.system_kind, '') = ''
                            AND r.user_id = scoped_job.created_by
                            AND r.profile_id = task_profile.id
                            AND NOT EXISTS (
                              SELECT 1 FROM task_dependencies dependency
                              JOIN jobs prerequisite
                                ON prerequisite.id =
                                   dependency.depends_on_task_id
                              WHERE dependency.task_id = scoped_job.id
                                AND (
                                  prerequisite.status
                                    IN ('failed', 'cancelled')
                                  OR (
                                    dependency.required_status = 'review'
                                    AND prerequisite.status
                                      NOT IN ('review', 'done')
                                  )
                                  OR (
                                    dependency.required_status = 'done'
                                    AND prerequisite.status != 'done'
                                  )
                                  OR EXISTS (
                                    SELECT 1 FROM node_states node_state
                                    WHERE node_state.job_id = prerequisite.id
                                      AND node_state.status = 'failed'
                                  )
                                )
                            )
                        )
                      )
                    ORDER BY r.id LIMIT 1
                    """,
                    (master_parallel_limit(self.app.state.config),),
                ).fetchone()
                if not row:
                    db.execute("COMMIT")
                    return None
                master_job = db.execute(
                    "SELECT j.id, j.status FROM sessions s "
                    "JOIN jobs j ON j.id = s.job_id "
                    "WHERE s.id = ? "
                    "AND j.origin_master_session_id IS NOT NULL",
                    (row["session_id"],),
                ).fetchone()
                if master_job and master_job["status"] == "queued":
                    started = db.execute(
                        "UPDATE jobs SET status = 'running', "
                        "started_at = COALESCE(started_at, CURRENT_TIMESTAMP), "
                        "blocked_reason = NULL, updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = ? AND status = 'queued'",
                        (master_job["id"],),
                    )
                    if started.rowcount != 1:
                        db.execute("ROLLBACK")
                        return None
                    db.execute(
                        "UPDATE task_delegations SET start_state = 'started', "
                        "started_at = COALESCE(started_at, CURRENT_TIMESTAMP), "
                        "updated_at = CURRENT_TIMESTAMP WHERE job_id = ?",
                        (master_job["id"],),
                    )
                claimed = db.execute(
                    "UPDATE runs SET status = 'running', "
                    "started_at = CURRENT_TIMESTAMP, "
                    "heartbeat_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND status = 'queued'",
                    (row["id"],),
                )
                if claimed.rowcount != 1:
                    db.execute("ROLLBACK")
                    return None
                claimed_row = dict(
                    db.execute(
                        "SELECT * FROM runs WHERE id = ?", (row["id"],)
                    ).fetchone()
                )
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        self.add_event(
            claimed_row["id"],
            claimed_row["session_id"],
            claimed_row["project_id"],
            "run.started",
            {"runner": claimed_row["runner_id"]},
        )
        if master_job and self.app.state.master_projection is not None:
            self.app.state.master_projection.safe_project_task(int(master_job["id"]))
        return claimed_row

    def _reconstruct_text(self, run_id: int) -> str:
        """Rebuild the agent's message from streamed deltas already in the DB —
        so output is never lost even if a run is interrupted before its final save."""
        db = self.app.state.worker_db
        rows = db.execute(
            "SELECT payload FROM events WHERE run_id = ? AND type = 'message.delta' ORDER BY seq",
            (run_id,),
        ).fetchall()
        parts = []
        for r in rows:
            try:
                parts.append(json.loads(r["payload"]).get("text", ""))
            except Exception:
                pass
        return "".join(parts).strip()

    def _agent_name(self, run_id: int) -> str | None:
        return self.summaries.agent_name(run_id)

    async def _generate_title(
        self, proc: Any, cwd: str, user_msg: str, assistant_msg: str
    ) -> str:
        return await self.summaries.generate_title(proc, cwd, user_msg, assistant_msg)

    async def _write_auto_log(
        self, run: dict[str, Any], proc: Any, acp_sid: str
    ) -> None:
        await self.summaries.write_auto_log(run, proc, acp_sid)

    def _fail_interrupted(
        self, run_id: int, session_id: int, project_id: int | None, reason: str
    ) -> None:
        """Terminally close a run that lost its in-memory state (shutdown / crash /
        stale heartbeat). Salvages chat output, but keeps sidecar review output out of
        the main transcript."""
        db = self.app.state.worker_db
        with self.app.state.db_lock:
            cur = db.execute(
                "SELECT status, kind FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
            if not cur or cur["status"] != "running":
                return  # already finalized by someone else
            if str(cur["kind"]).startswith("message_review"):
                self._fail_message_review(run_id, session_id, project_id, reason)
                return
            if str(cur["kind"]).startswith("collab_"):
                self._fail_collaboration_run(run_id, session_id, project_id, reason)
                return
            salvaged = strip_runner_preamble(self._reconstruct_text(run_id))
            if salvaged:
                db.execute(
                    "INSERT INTO messages(session_id, role, content, author, run_id) VALUES (?, 'assistant', ?, ?, ?)",
                    (session_id, salvaged, self._agent_name(run_id), run_id),
                )
            self.add_event(
                run_id, session_id, project_id, "run.failed", {"error": reason}
            )
            db.execute(
                "UPDATE runs SET status = 'failed', error = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'",
                (reason, run_id),
            )
            mode = db.execute(
                "SELECT mode FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if mode and mode["mode"] == "master":
                changed = master_focus.apply_pending_if_idle(
                    db, master_session_id=session_id
                )
                if changed:
                    self.app.state.hub.notify(session_id)
        self._fail_job(session_id, reason, run_id)

    def _is_recoverable_agent_history_error(self, exc: Exception) -> bool:
        detail = str(exc)
        return (
            "property_name_above_max_length" in detail
            or "Invalid property name" in detail
            or ("input[" in detail and ".arguments" in detail and "too long" in detail)
        )

    def reap_stale_runs(self, stale_seconds: int) -> None:
        self.reaper.reap_stale_runs(stale_seconds)

    def reap_stale_run_blockers(self, stale_seconds: int) -> int:
        return self.reaper.reap_stale_run_blockers(stale_seconds)

    def _mark_job_failed(self, job: sqlite3.Row | dict[str, Any], error: str) -> int:
        return self.reaper.mark_job_failed(job, error)

    def reap_orphaned_jobs(self) -> int:
        return self.reaper.reap_orphaned_jobs()

    async def _heartbeat(self, run_id: int, interval: float) -> None:
        db = self.app.state.worker_db
        try:
            while True:
                await asyncio.sleep(interval)
                with self.app.state.db_lock:
                    db.execute(
                        "UPDATE runs SET heartbeat_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (run_id,),
                    )
                    row = db.execute(
                        "SELECT collaboration_id FROM runs WHERE id = ?", (run_id,)
                    ).fetchone()
                    if row and row["collaboration_id"]:
                        db.execute(
                            "UPDATE runs SET heartbeat_at = CURRENT_TIMESTAMP WHERE id = (SELECT parent_run_id FROM prompt_collaborations WHERE id = ?)",
                            (row["collaboration_id"],),
                        )
        except asyncio.CancelledError as _exc:
            raise

    def add_event(
        self,
        run_id: int,
        session_id: int,
        project_id: int | None,
        event_type: str,
        payload: dict[str, Any],
    ) -> int | None:
        db = self.app.state.worker_db
        # MAX(seq)+1 and the insert are one critical section. Media threads, route
        # handlers, and worker tasks can otherwise allocate the same sequence.
        with self.app.state.db_lock:
            live = db.execute(
                "SELECT r.status FROM runs r JOIN sessions s ON s.id = r.session_id WHERE r.id = ? AND s.id = ?",
                (run_id, session_id),
            ).fetchone()
            if not live:
                return None
            if (
                event_type
                in {
                    "message.delta",
                    "reasoning.delta",
                    "tool.start",
                    "tool.complete",
                    "approval.request",
                }
                and live["status"] != "running"
            ):
                return None
            seq_row = db.execute(
                "SELECT COALESCE(MAX(seq), 0) + 1 AS next_seq FROM events WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            seq = _as_int(seq_row["next_seq"])
            cursor = db.execute(
                "INSERT INTO events(run_id, session_id, project_id, seq, type, payload) VALUES (?, ?, ?, ?, ?, ?)",
                (run_id, session_id, project_id, seq, event_type, json.dumps(payload)),
            )
            event_id = _as_int(cursor.lastrowid)
        self.app.state.hub.notify(session_id)  # wake live streams immediately
        projection = getattr(self.app.state, "master_projection", None)
        if projection is not None:
            projection.observe_worker_event(
                event_id=event_id,
                run_id=run_id,
                session_id=session_id,
                event_type=event_type,
                payload=payload,
            )
        return event_id

    def _advance_goal(self, run: dict[str, Any], answer: str) -> None:
        self.advancers.advance_goal(run, answer, self.add_event)

    def _advance_job(self, run: dict[str, Any], answer: str) -> None:
        if run.get("kind") == GRAPH_NODE_RUN_KIND:
            self.graph_advancers.advance_run(run, answer, self.add_event)
            return
        self.advancers.advance_job(
            run, answer, self.add_event, self._produced_artifacts
        )

    def _complete_message_review(
        self, run: dict[str, Any], answer: str, stop_reason: str | None
    ) -> bool:
        kind = run.get("kind")
        if kind not in {"message_review", "message_review_merge"}:
            return False
        db = self.app.state.worker_db
        run_id = _as_int(run["id"])
        session_id = _as_int(run["session_id"])
        project_id = run.get("project_id")
        parsed = parse_review_output(answer) if kind == "message_review" else None
        with self.app.state.db_lock:
            # Make the run transition the race arbiter. A savepoint keeps the run
            # and review row atomic; if cancellation won, no result lands.
            db.execute("SAVEPOINT finish_message_review")
            try:
                completed = (
                    db.execute(
                        "UPDATE runs SET status = 'completed', finished_at = CURRENT_TIMESTAMP "
                        "WHERE id = ? AND status = 'running'",
                        (run_id,),
                    ).rowcount
                    > 0
                )
                if not completed:
                    db.execute("ROLLBACK TO finish_message_review")
                    db.execute("RELEASE finish_message_review")
                    return True
                if kind == "message_review_merge":
                    db.execute(
                        """
                        UPDATE message_reviews
                        SET status = 'done', revised_content = ?, suggested_next_move = 'replace_answer',
                            merge_transcript = ?, error = NULL, updated_at = CURRENT_TIMESTAMP
                        WHERE run_id = ?
                        """,
                        (answer, answer, run_id),
                    )
                else:
                    assert parsed is not None
                    db.execute(
                        """
                        UPDATE message_reviews
                        SET status = 'done', verdict = ?, gaps = ?, depends_on_input = ?, revised_content = ?,
                            suggested_next_move = ?, raw_transcript = ?, error = NULL, updated_at = CURRENT_TIMESTAMP
                        WHERE run_id = ?
                        """,
                        (
                            parsed["verdict"],
                            json.dumps(parsed["gaps"]),
                            json.dumps(parsed["depends_on_input"]),
                            parsed["revised_content"],
                            parsed["suggested_next_move"],
                            parsed["raw_transcript"],
                            run_id,
                        ),
                    )
                row = db.execute(
                    "SELECT * FROM message_reviews WHERE run_id = ?", (run_id,)
                ).fetchone()
                completed_review = review_payload(row) if row else None
                db.execute("RELEASE finish_message_review")
            except Exception:
                with suppress(sqlite3.Error):
                    db.execute("ROLLBACK TO finish_message_review")
                    db.execute("RELEASE finish_message_review")
                raise
            # Notify only after the transaction commits; otherwise an SSE reader can
            # wake before the rows are visible and miss the final wake-up.
            if completed_review:
                self.add_event(
                    run_id,
                    session_id,
                    project_id,
                    "message_review.completed",
                    {"review": completed_review},
                )
            self.add_event(
                run_id,
                session_id,
                project_id,
                "run.completed",
                {"stop_reason": stop_reason, "kind": kind},
            )
        return True

    def _collaboration_profile(self, profile_id: int) -> dict[str, Any]:
        row = self.app.state.worker_db.execute(
            "SELECT * FROM profiles WHERE id = ?", (profile_id,)
        ).fetchone()
        return dict(row) if row else {}

    def _emit_collaboration_child_event(
        self,
        event_type: str,
        run: dict[str, Any] | sqlite3.Row,
        status: str,
        text: str = "",
        error: str | None = None,
        collab: dict[str, Any] | sqlite3.Row | None = None,
        profile: dict[str, Any] | None = None,
    ) -> None:
        kind = str(
            run["kind"] if isinstance(run, sqlite3.Row) else run.get("kind") or ""
        )
        if not kind.startswith("collab_") or kind in {
            "collab_brainstorm",
            "collab_debate",
        }:
            return
        db = self.app.state.worker_db
        collab_id = (
            run["collaboration_id"]
            if isinstance(run, sqlite3.Row)
            else run.get("collaboration_id")
        )
        if not collab_id:
            return
        collab = (
            collab
            or db.execute(
                "SELECT * FROM prompt_collaborations WHERE id = ?", (collab_id,)
            ).fetchone()
        )
        if not collab:
            return
        profile = profile or self._collaboration_profile(
            _as_int(
                run["profile_id"]
                if isinstance(run, sqlite3.Row)
                else run.get("profile_id") or 0
            )
        )
        run_id = _as_int(run["id"] if isinstance(run, sqlite3.Row) else run["id"])
        session_id = _as_int(
            run["session_id"] if isinstance(run, sqlite3.Row) else run["session_id"]
        )
        project_id = (
            run["project_id"] if isinstance(run, sqlite3.Row) else run.get("project_id")
        )
        role = (
            run["collaboration_role"]
            if isinstance(run, sqlite3.Row)
            else run.get("collaboration_role")
        )
        self.add_event(
            run_id,
            session_id,
            project_id,
            f"collaboration.child.{event_type}",
            collaboration_card_payload(
                dict(collab), run_id, profile, role, status, text, error
            ),
        )

    def _debate_round_target(self) -> int:
        return app_settings.get_collaboration_settings(self.app.state.worker_db)[
            "debate_rounds"
        ]

    def _queue_collaboration_run(
        self,
        collab: sqlite3.Row,
        profile: dict[str, Any],
        prompt: str,
        kind: str,
        role: str,
    ) -> int:
        db = self.app.state.worker_db
        cur = db.execute(
            """
            INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, model, hermes_home, kind, collaboration_id, collaboration_role)
            VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)
            """,
            (
                collab["session_id"],
                collab["project_id"],
                collab["user_id"],
                profile["id"],
                profile["runner_id"],
                prompt,
                profile["default_model"],
                profile["hermes_home"],
                kind,
                collab["id"],
                role,
            ),
        )
        run_id = _as_int(cur.lastrowid)
        ids = [_as_int(x) for x in _json_array(collab["child_run_ids"])]
        ids.append(run_id)
        db.execute(
            "UPDATE prompt_collaborations SET child_run_ids = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
            (json.dumps(ids), collab["id"]),
        )
        self.add_event(
            run_id,
            collab["session_id"],
            collab["project_id"],
            "run.queued",
            {
                "runner": profile["runner_id"],
                "kind": kind,
                "collaboration_id": collab["id"],
                "role": role,
            },
        )
        run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run:
            self._emit_collaboration_child_event(
                "queued", run, "queued", collab=collab, profile=profile
            )
        return run_id

    def _add_collaboration_progress(
        self, collab: sqlite3.Row, text: str | None = None
    ) -> None:
        # Heartbeat the parent run (keeps the stale reaper away). Progress prose
        # is optional now — the collaboration cards already show per-agent
        # status, so the parent bubble only streams the final synthesis.
        parent_id = collab["parent_run_id"]
        if not parent_id:
            return
        self.app.state.worker_db.execute(
            "UPDATE runs SET heartbeat_at = CURRENT_TIMESTAMP WHERE id = ?",
            (parent_id,),
        )
        if text:
            self.add_event(
                _as_int(parent_id),
                collab["session_id"],
                collab["project_id"],
                "message.delta",
                {"text": text},
            )

    def _finish_collaboration(
        self,
        collab: sqlite3.Row,
        outputs: list[dict[str, Any]],
        synthesis: str,
        stop_reason: str | None,
    ) -> None:
        db = self.app.state.worker_db
        parent_id = _as_int(collab["parent_run_id"])
        final = format_final(collab["mode"], collab["prompt"], outputs, synthesis)
        with self.app.state.db_lock:
            # Parent completion is the linearization point against cancel_run. Keep
            # the collaboration transition + final message in one transaction so a
            # cancelled collaboration can never receive a late assistant answer.
            db.execute("SAVEPOINT finish_collaboration")
            try:
                completed = (
                    db.execute(
                        "UPDATE runs SET status = 'completed', finished_at = CURRENT_TIMESTAMP "
                        "WHERE id = ? AND status = 'running'",
                        (parent_id,),
                    ).rowcount
                    > 0
                )
                collaboration_done = state.guarded_transition(
                    db,
                    "prompt_collaborations",
                    _as_int(collab["id"]),
                    "done",
                    state.non_terminal(state.COLLABORATION),
                    set_extra="updated_at = CURRENT_TIMESTAMP",
                )
                if not completed or not collaboration_done:
                    db.execute("ROLLBACK TO finish_collaboration")
                    db.execute("RELEASE finish_collaboration")
                    return
                msg = db.execute(
                    "INSERT INTO messages(session_id, role, content, author, run_id, output_links) "
                    "VALUES (?, 'assistant', ?, ?, ?, '[]')",
                    (collab["session_id"], final, collab["mode"].title(), parent_id),
                )
                db.execute(
                    "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (collab["session_id"],),
                )
                db.execute(
                    "UPDATE prompt_collaborations SET final_message_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (msg.lastrowid, collab["id"]),
                )
                message_id = msg.lastrowid
                db.execute("RELEASE finish_collaboration")
            except Exception:
                with suppress(sqlite3.Error):
                    db.execute("ROLLBACK TO finish_collaboration")
                    db.execute("RELEASE finish_collaboration")
                raise
            # As above, publish only after the transaction is visible.
            self.add_event(
                parent_id,
                collab["session_id"],
                collab["project_id"],
                "message.complete",
                {"message_id": message_id, "text": final, "output_links": []},
            )
            self.add_event(
                parent_id,
                collab["session_id"],
                collab["project_id"],
                "run.completed",
                {"stop_reason": stop_reason, "kind": f"collab_{collab['mode']}"},
            )

    def _complete_collaboration_run(
        self, run: dict[str, Any], answer: str, stop_reason: str | None
    ) -> bool:
        kind = str(run.get("kind") or "")
        if not kind.startswith("collab_") or kind in {
            "collab_brainstorm",
            "collab_debate",
        }:
            return False
        db = self.app.state.worker_db
        collab_id = run.get("collaboration_id")
        if not collab_id:
            return False
        run_id = _as_int(run["id"])
        session_id = _as_int(run["session_id"])
        project_id = run.get("project_id")
        with self.app.state.db_lock:
            collab = db.execute(
                "SELECT * FROM prompt_collaborations WHERE id = ?", (collab_id,)
            ).fetchone()
            if not collab:
                return False
            profile = self._collaboration_profile(_as_int(run.get("profile_id") or 0))
            outputs = loads_list(collab["child_outputs"])
            outputs = [o for o in outputs if _as_int(o.get("run_id") or 0) != run_id]
            # Strip runner banners/skills dumps before they land in cards or later
            # synthesis prompts (Pi often prefixes the real answer with a catalog).
            clean_answer = strip_runner_preamble(answer)
            if not kind.endswith("_synthesis"):
                outputs.append(
                    {
                        "run_id": run_id,
                        "profile_id": profile.get("id"),
                        "profile_name": profile.get("name")
                        or self._agent_name(run_id)
                        or "Agent",
                        "runner_id": profile.get("runner_id") or run.get("runner_id"),
                        "role": run.get("collaboration_role") or "participant",
                        "content": clean_answer,
                    }
                )
                db.execute(
                    "UPDATE prompt_collaborations SET child_outputs = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (json.dumps(outputs), collab_id),
                )
            completed = (
                db.execute(
                    "UPDATE runs SET status = 'completed', finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'",
                    (run_id,),
                ).rowcount
                > 0
            )
            if completed:
                self.add_event(
                    run_id,
                    session_id,
                    project_id,
                    "run.completed",
                    {
                        "stop_reason": stop_reason,
                        "kind": kind,
                        "collaboration_id": collab_id,
                    },
                )
                self._emit_collaboration_child_event(
                    "completed",
                    run,
                    "done",
                    clean_answer,
                    collab=collab,
                    profile=profile,
                )
            collab = db.execute(
                "SELECT * FROM prompt_collaborations WHERE id = ?", (collab_id,)
            ).fetchone()
            if not collab:
                return True

            if kind == "collab_brainstorm_child":
                # Completeness comes from the live runs table, NOT from the
                # child_run_ids JSON — the request thread may not have persisted
                # that list yet when the first child finishes, and an empty list
                # used to make this conclude "all done" and synthesize after one
                # child. profile_ids is written when the collaboration row is
                # created (before any child is queued), so it is the reliable
                # expected child count: synthesize only once every expected child
                # exists AND none is still in flight.
                expected = len(_json_array(collab["profile_ids"]))
                created = db.execute(
                    "SELECT COUNT(*) AS c FROM runs WHERE collaboration_id = ? AND kind = 'collab_brainstorm_child'",
                    (collab_id,),
                ).fetchone()["c"]
                in_flight = db.execute(
                    "SELECT COUNT(*) AS c FROM runs WHERE collaboration_id = ? AND kind = 'collab_brainstorm_child' AND status IN ('queued','running')",
                    (collab_id,),
                ).fetchone()["c"]
                all_children_done = created >= max(expected, 1) and in_flight == 0
                self._add_collaboration_progress(collab)
                if all_children_done and not collab["synthesis_run_id"]:
                    outputs = loads_list(collab["child_outputs"])
                    synth_profile = self._collaboration_profile(
                        _as_int(_json_array(collab["profile_ids"])[0])
                    )
                    synth_id = self._queue_collaboration_run(
                        collab,
                        synth_profile,
                        build_brainstorm_synthesis_prompt(collab["prompt"], outputs),
                        "collab_brainstorm_synthesis",
                        "synthesis",
                    )
                    db.execute(
                        "UPDATE prompt_collaborations SET synthesis_run_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                        (synth_id, collab_id),
                    )
                    # Stream the result header now; the synthesis text follows via
                    # forwarded deltas, so the final message flows in live.
                    self._add_collaboration_progress(
                        collab, final_header(collab["mode"], collab["prompt"]) + "\n\n"
                    )
                return True

            if kind.startswith("collab_debate_") and kind != "collab_debate_synthesis":
                profile_ids = [_as_int(x) for x in _json_array(collab["profile_ids"])]
                target_rounds = self._debate_round_target()
                debate_outputs = [o for o in outputs if o.get("role") != "synthesis"]
                if len(debate_outputs) < target_rounds:
                    round_number = len(debate_outputs) + 1
                    role = debate_round_role(round_number)
                    next_profile = self._collaboration_profile(
                        profile_ids[(round_number - 1) % max(1, len(profile_ids))]
                    )
                    if role == "rebuttal":
                        prompt = build_debate_rebuttal_prompt(
                            collab["prompt"], debate_outputs[-1], next_profile
                        )
                    else:
                        prompt = build_debate_followup_prompt(
                            collab["prompt"], debate_outputs, next_profile, role
                        )
                    self._queue_collaboration_run(
                        collab, next_profile, prompt, f"collab_debate_{role}", role
                    )
                    self._add_collaboration_progress(collab)
                    return True
                synth_profile = self._collaboration_profile(profile_ids[0])
                synth_id = self._queue_collaboration_run(
                    collab,
                    synth_profile,
                    build_debate_synthesis_prompt(collab["prompt"], outputs),
                    "collab_debate_synthesis",
                    "synthesis",
                )
                db.execute(
                    "UPDATE prompt_collaborations SET synthesis_run_id = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (synth_id, collab_id),
                )
                self._add_collaboration_progress(
                    collab, final_header(collab["mode"], collab["prompt"]) + "\n\n"
                )
                return True

            if kind in {"collab_brainstorm_synthesis", "collab_debate_synthesis"}:
                self._finish_collaboration(
                    collab, loads_list(collab["child_outputs"]), answer, stop_reason
                )
                return True
        return True

    def _fail_collaboration_run(
        self, run_id: int, session_id: int, project_id: int | None, error: str
    ) -> None:
        db = self.app.state.worker_db
        row = db.execute(
            "SELECT collaboration_id FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if not row or not row["collaboration_id"]:
            return
        collab = db.execute(
            "SELECT * FROM prompt_collaborations WHERE id = ?",
            (row["collaboration_id"],),
        ).fetchone()
        if not collab:
            return
        state.guarded_transition(
            db,
            "prompt_collaborations",
            _as_int(collab["id"]),
            "failed",
            state.non_terminal(state.COLLABORATION),
            set_extra="error = ?, updated_at = CURRENT_TIMESTAMP",
            set_params=(error,),
        )
        parent_id = collab["parent_run_id"]
        failed_run = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        failed_profile = self._collaboration_profile(
            _as_int(failed_run["profile_id"] if failed_run else 0)
        )
        siblings = db.execute(
            "SELECT * FROM runs WHERE collaboration_id = ? AND id != ? AND (? IS NULL OR id != ?) AND status IN ('queued','running')",
            (collab["id"], run_id, parent_id, parent_id),
        ).fetchall()
        db.execute(
            "UPDATE runs SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP WHERE collaboration_id = ? AND id != ? AND (? IS NULL OR id != ?) AND status IN ('queued','running')",
            (collab["id"], run_id, parent_id, parent_id),
        )
        for sibling in siblings:
            sid = _as_int(sibling["id"])
            self.add_event(
                sid,
                sibling["session_id"],
                sibling["project_id"],
                "run.cancelled",
                {"kind": "collaboration"},
            )
            self._emit_collaboration_child_event(
                "cancelled", sibling, "cancelled", collab=collab
            )
            self.cancel(sid)
        state.guarded_transition(
            db,
            "runs",
            run_id,
            "failed",
            ("queued", "running"),
            set_extra="error = ?, finished_at = CURRENT_TIMESTAMP",
            set_params=(error,),
        )
        if failed_run:
            self._emit_collaboration_child_event(
                "failed",
                failed_run,
                "failed",
                error=error,
                collab=collab,
                profile=failed_profile,
            )
        if parent_id:
            db.execute(
                "UPDATE runs SET status = 'failed', error = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'",
                (error, parent_id),
            )
            self.add_event(
                _as_int(parent_id),
                collab["session_id"],
                collab["project_id"],
                "run.failed",
                {"error": error, "kind": f"collab_{collab['mode']}"},
            )
        self.add_event(
            run_id,
            session_id,
            project_id,
            "run.failed",
            {"error": error, "kind": "collaboration"},
        )

    def _fail_message_review(
        self, run_id: int, session_id: int, project_id: int | None, error: str
    ) -> None:
        db = self.app.state.worker_db
        db.execute(
            "UPDATE message_reviews SET status = 'failed', error = ?, updated_at = CURRENT_TIMESTAMP WHERE run_id = ?",
            (error, run_id),
        )
        row = db.execute(
            "SELECT * FROM message_reviews WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row:
            self.add_event(
                run_id,
                session_id,
                project_id,
                "message_review.failed",
                {"review": review_payload(row), "error": error},
            )
        self.add_event(
            run_id,
            session_id,
            project_id,
            "run.failed",
            {"error": error, "kind": "message_review"},
        )
        db.execute(
            "UPDATE runs SET status = 'failed', error = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'",
            (error, run_id),
        )

    def _fail_run_exception(self, run: dict[str, Any], detail: str) -> bool:
        """Persist an execution/setup exception iff the run is still live."""
        detail = format_rpc_error(detail)
        db = self.app.state.worker_db
        run_id = _as_int(run["id"])
        session_id = _as_int(run["session_id"])
        project_id = run.get("project_id")
        with self.app.state.db_lock:
            failed = (
                db.execute(
                    "UPDATE runs SET status = 'failed', error = ?, finished_at = CURRENT_TIMESTAMP "
                    "WHERE id = ? AND status = 'running'",
                    (detail, run_id),
                ).rowcount
                > 0
            )
            if not failed:
                return False
            if str(run.get("kind", "")).startswith("message_review"):
                self._fail_message_review(run_id, session_id, project_id, detail)
                return True
            if str(run.get("kind", "")).startswith("collab_"):
                self._fail_collaboration_run(run_id, session_id, project_id, detail)
                return True
            cur = db.execute(
                "INSERT INTO messages(session_id, role, content, run_id) "
                "VALUES (?, 'error', ?, ?)",
                (session_id, f"Run failed: {detail}", run_id),
            )
            self.add_event(
                run_id,
                session_id,
                project_id,
                "message.complete",
                {"message_id": cur.lastrowid, "text": f"Run failed: {detail}"},
            )
            self.add_event(
                run_id, session_id, project_id, "run.failed", {"error": detail}
            )
            mode = db.execute(
                "SELECT mode FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if mode and mode["mode"] == "master":
                master_focus.apply_pending_if_idle(db, master_session_id=session_id)
        self._fail_job(session_id, detail, run_id)
        return True

    def _fail_job(self, session_id: int, error: str, run_id: int | None = None) -> None:
        """Terminally record a failed linear step or pause a failed graph node."""
        db = self.app.state.worker_db
        with self.app.state.db_lock:
            srow = db.execute(
                "SELECT job_id FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            if not srow or not srow["job_id"]:
                return
            job = db.execute(
                "SELECT * FROM jobs WHERE id = ?", (srow["job_id"],)
            ).fetchone()
            if not job or job["status"] != "running":
                return
            if job["engine"] == "graph":
                if run_id is None:
                    return
                run = db.execute(
                    "SELECT * FROM runs WHERE id = ?", (run_id,)
                ).fetchone()
                if run:
                    self.graph_advancers.fail_run(dict(run), error, self.add_event)
                return
            self._mark_job_failed(job, error)
            self.app.state.task_delegation.prerequisite_changed(
                int(job["id"]), connection=db
            )

    def _continue_after_timeout(self, run: dict[str, Any]) -> dict[str, Any]:
        """Timeout auto-continuation for job runs (Phase-1 slice 5, T5). The caller
        holds db_lock and has already marked the timed-out run failed and salvaged
        its streamed text.

        Returns ``{}`` when this run is not a continuable job turn (chat, goal,
        draft, and other non-job runs keep their pre-slice-5 timeout behavior),
        ``{"capped": True, "limit": n}`` when the chain has used all its automatic
        continuations (the caller then fails the job loudly), or the enqueued
        continuation's ``{"run_id", "continuation", "limit"}``.

        The continuation is a genuine resume: same session (the persistent ACP
        session keeps the agent's context), same job binding (so a repo job's cwd
        resolves to the same worktree), and a "continue from where it stopped"
        prompt - never a re-brief.
        """
        db = self.app.state.worker_db
        run_id = _as_int(run["id"])
        session_id = _as_int(run["session_id"])
        srow = db.execute(
            "SELECT job_id FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        if not srow or not srow["job_id"]:
            return {}
        job = db.execute(
            "SELECT * FROM jobs WHERE id = ?", (srow["job_id"],)
        ).fetchone()
        if not job or job["status"] != "running":
            return {}
        kind = str(run.get("kind") or "")
        is_node_run = kind == GRAPH_NODE_RUN_KIND
        if kind not in ("", "chat") and not is_node_run:
            return {}  # drafts/media/other special runs never continue
        used = _as_int(run.get("continuation_count") or 0)
        limit = app_settings.get_continuation_limit(self.app.state.config)
        if used >= limit:
            return {"capped": True, "limit": limit}
        attempt = None
        if is_node_run:
            attempt = db.execute(
                "SELECT id, node_id, status, version FROM node_states WHERE run_id = ? AND job_id = ?",
                (run_id, job["id"]),
            ).fetchone()
            if not attempt or attempt["status"] != "running":
                return {}  # a rerun/cancel superseded this attempt; don't resurrect it
        # Slice 12 (T10 rung a): a pending satpam steer rides into exactly this
        # continuation turn. Consumed here (cleared below) so it fires once.
        steer_note = None
        try:
            wrow = db.execute(
                "SELECT steer_pending FROM satpam_watch WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            steer_note = wrow["steer_pending"] if wrow else None
        except sqlite3.Error:
            logging.getLogger("proxima.satpam").exception(
                "steer lookup failed (fail-quiet)"
            )
        cur = db.execute(
            "INSERT INTO runs(session_id, project_id, user_id, profile_id, runner_id, status, prompt, "
            "model, hermes_home, kind, continued_from_run_id, continuation_count) "
            "VALUES (?, ?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                run.get("project_id"),
                run["user_id"],
                run["profile_id"],
                run["runner_id"],
                wf.build_continuation_prompt(used + 1, limit, steer=steer_note),
                run.get("model"),
                run.get("hermes_home"),
                kind or "chat",
                run_id,
                used + 1,
            ),
        )
        new_run_id = _as_int(cur.lastrowid)
        if attempt is not None:
            # Re-attach the still-running node to its continuation run, so the
            # graph advancers accept the continuation's result as this attempt.
            reattached = state.guarded_node_transition(
                db,
                _as_int(attempt["id"]),
                "running",
                ("running",),
                _as_int(attempt["version"]),
                run_id=new_run_id,
                expected_run_id=run_id,
            )
            if not reattached:
                # Lost the race to a concurrent cancel/rerun - drop the continuation.
                db.execute(
                    "UPDATE runs SET status = 'cancelled', finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'queued'",
                    (new_run_id,),
                )
                return {}
        else:
            # Keep the linear step's run pointer on the live run so the Tasks UI
            # (and slice 12's satpam) follow the continuation, not the dead turn.
            steps = _json_array(job["steps_state"])
            idx = _as_int(job["current_step_idx"])
            if 0 <= idx < len(steps):
                steps[idx]["run_id"] = new_run_id
                db.execute(
                    "UPDATE jobs SET steps_state = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                    (json.dumps(steps), job["id"]),
                )
        if steer_note:
            try:
                db.execute(
                    "UPDATE satpam_watch SET steer_pending = NULL, updated_at = CURRENT_TIMESTAMP "
                    "WHERE session_id = ?",
                    (session_id,),
                )
            except sqlite3.Error:
                logging.getLogger("proxima.satpam").exception(
                    "steer clear failed (fail-quiet)"
                )
        payload = {
            "runner": run["runner_id"],
            "job": job["id"],
            "continuation": used + 1,
            "continuation_limit": limit,
            "continued_from_run_id": run_id,
        }
        if attempt is not None:
            payload["node_id"] = attempt["node_id"]
        self.add_event(
            new_run_id, session_id, run.get("project_id"), "run.queued", payload
        )
        return {"run_id": new_run_id, "continuation": used + 1, "limit": limit}

    def _produced_artifacts(
        self, job: dict[str, Any] | sqlite3.Row, since_iso: str | None
    ) -> list[dict[str, Any]]:
        """What this step produced (files modified since it started), typed for preview."""
        db = self.app.state.worker_db
        if not job["project_id"]:
            return []
        prow = db.execute(
            "SELECT id, path, path_identity, slug FROM projects WHERE id = ?",
            (job["project_id"],),
        ).fetchone()
        if not prow:
            return []
        from datetime import timezone

        ts = since_iso or job["started_at"]
        start = 0.0
        if ts:
            try:
                dt = datetime.fromisoformat(
                    ts
                )  # iso_now() is ISO-8601; DB timestamps also parse
            except Exception:
                try:
                    dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
                except Exception:
                    dt = None
            if dt is not None:
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                start = dt.timestamp() - 5
        # Container-relative record language (#139): scan the container root
        # through the layout map, like the chat-run output scan.
        layout = layout_map.project_layout(db, prow)
        artifacts = scan_project_artifacts(
            layout.container_root,
            start,
            artifacts_rel=layout.rel_paths["artifacts"],
            deliverable_rels=layout.deliverable_dir_rels(),
        )
        return file_targets.add_artifact_targets(db, prow, artifacts)

    async def execute_run(self, run: dict[str, Any]) -> None:
        db = self.app.state.worker_db
        cfg = self.app.state.config
        run_id = _as_int(run["id"])
        session_id = _as_int(run["session_id"])
        project_id = run["project_id"]
        chunks: list[str] = []
        hb_task: asyncio.Task | None = None
        synth_parent_id: int | None = None
        turn_before: dict[str, dict[str, Any]] | None = None
        turn_root: Path | None = None
        tool_write_event_seen = False
        project_activity_lease = None
        guarded_runner_key = None
        # (spec, profile home) of the runner this run actually spawned, captured
        # for the post-run credential publish in `finally`.
        credential_target: tuple[Any, str] | None = None
        try:
            mode_row = db.execute(
                "SELECT mode FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            session_mode = (mode_row["mode"] if mode_row else None) or "chat"
            # Deterministic script step (T6): executed as a subprocess by the
            # script runner, never through a runner/ACP session. Everything
            # below this point is agent-session machinery it must not touch.
            if str(run.get("kind") or "") == SCRIPT_NODE_RUN_KIND:
                script_activity_lease = None
                if project_id:
                    script_project = db.execute(
                        "SELECT id, path FROM projects WHERE id = ?",
                        (project_id,),
                    ).fetchone()
                    if script_project and script_project["path"]:
                        with container_mutation_lock(db, script_project):
                            script_activity_lease = acquire_container_activity_lease(
                                db,
                                script_project,
                            )
                try:
                    if script_activity_lease is None:
                        await self.script_runner.execute(run)
                    else:
                        await self.script_runner.execute(
                            run,
                            activity_lease=script_activity_lease,
                        )
                finally:
                    if script_activity_lease is not None and not getattr(
                        script_activity_lease,
                        "_retained_for_writer_tree",
                        False,
                    ):
                        # Only release after script_runner proved tree exit.
                        # Unproven stops transfer the lease to a tree monitor.
                        if not getattr(
                            script_activity_lease,
                            "_released",
                            False,
                        ):
                            script_activity_lease.release()
                return
            hermes_home = run["hermes_home"] or ""
            spec = runner_spec(run["runner_id"])
            credential_target = (spec, str(hermes_home))
            codex_master = (
                session_mode == "master"
                and getattr(spec, "protocol", "acp") == "codex-app-server"
            )
            master_tool_specs = master_dynamic_tools() if codex_master else None
            cwd = str(Path(cfg["workspace_root"]) / "scratch")
            if session_mode == "master":
                cwd = master_runtime.prepare_master_runtime(
                    cfg,
                    runner_id=str(run["runner_id"]),
                    managed_home=str(hermes_home),
                )
            project_name: str | None = None
            project_slug: str | None = None
            project_layout: layout_map.ProjectLayout | None = None
            project_container: Path | None = None
            project_ops: Path | None = None
            row = None
            if project_id:
                row = db.execute(
                    "SELECT id, name, slug, path, path_identity "
                    "FROM projects WHERE id = ?",
                    (project_id,),
                ).fetchone()
                if row and row["path"]:
                    with container_mutation_lock(db, row):
                        project_activity_lease = acquire_container_activity_lease(
                            db, row
                        )
                        project_container = container_root(row)
                        cwd = str(project_container)
                        project_name, project_slug = row["name"], row["slug"]
                        project_ops = ops_root(db, row)
                        # Where this project keeps wiki/artifacts/scripts/
                        # uploads (per-project layout map, prune C4).
                        project_layout = layout_map.project_layout(db, row)
            # Ops-owned work runs in the physical Ops Area. General chat keeps its
            # Container cwd for compatibility. A project-less job gets scratch.
            jrow = db.execute(
                "SELECT s.job_id, s.workflow_id, pa.kind AS target_kind, "
                "EXISTS(SELECT 1 FROM task_delegations td WHERE td.job_id = s.job_id) "
                "AS is_delegated_task "
                "FROM sessions s "
                "LEFT JOIN jobs j ON j.id = s.job_id "
                "LEFT JOIN project_areas pa ON pa.id = j.target_area_id "
                "WHERE s.id = ?",
                (session_id,),
            ).fetchone()
            is_job = bool(jrow and jrow["job_id"])
            is_build = bool(
                jrow and jrow["workflow_id"]
            )  # a workflow iterate/test chat
            if row and (
                session_mode == "design"
                or str(run.get("kind") or "") == "brand_guide"
                or (is_job and jrow["target_kind"] == "ops")
            ):
                cwd = str(ops_root(db, row))
            if is_job and not project_id:
                cwd = str(Path(cwd) / "workflow-runs" / f"job-{jrow['job_id']}")
            graph_node_touches_repo: bool | None = None
            if is_job and str(run.get("kind") or "") == GRAPH_NODE_RUN_KIND:
                node_row = db.execute(
                    "SELECT ns.node_id, j.graph FROM node_states ns "
                    "JOIN jobs j ON j.id = ns.job_id WHERE ns.run_id = ?",
                    (run_id,),
                ).fetchone()
                graph_node_touches_repo = bool(
                    node_row
                ) and graph_mod.node_touches_repo(
                    node_row["graph"],
                    str(node_row["node_id"]),
                )
                if (
                    not jrow["is_delegated_task"]
                    and not graph_node_touches_repo
                    and project_ops is not None
                ):
                    cwd = str(project_ops)
            # Repo jobs (Phase-1 slice 2): a job with an active worktree runs
            # THERE, never in the primary tree. A worktree that vanished from
            # disk fails the run loudly instead of silently falling back to
            # (and editing) the primary tree.
            if is_job:
                wt = db.execute(
                    "SELECT worktree_path FROM job_worktrees WHERE job_id = ? AND status = 'active'",
                    (jrow["job_id"],),
                ).fetchone()
                if wt:
                    # Graph plans bind per JOB-IN-PLAN (slice 3): only a node
                    # tagged touches_repo works in the worktree; its Ops
                    # siblings keep the physical Ops root. Linear jobs bind at
                    # the job level, exactly as slice 2 shipped.
                    in_worktree = True
                    if (
                        graph_node_touches_repo is not None
                        and not jrow["is_delegated_task"]
                    ):
                        in_worktree = graph_node_touches_repo
                    if in_worktree:
                        if not Path(wt["worktree_path"]).is_dir():
                            raise RuntimeError(
                                f"job worktree missing on disk: {wt['worktree_path']} - restart the job to re-cut it"
                            )
                        cwd = wt["worktree_path"]
            Path(cwd).mkdir(parents=True, exist_ok=True)
            # Hands-on Chat keeps a bounded pre-turn file journal. Only changed
            # paths are persisted after the assistant message exists; job/Master
            # sessions use job-scoped checkpoints instead.
            if session_mode == "chat" and project_id and not is_job and not is_build:
                turn_root = Path(cwd)
                turn_before = turn_restore.capture_snapshot(turn_root)

            # Collaboration synthesis streams into the PARENT run's bubble too, so
            # the Brainstorm/Debate result flows in like a normal reply instead of
            # appearing all at once (the header was already streamed at queue time).
            if str(run.get("kind") or "").endswith("_synthesis") and run.get(
                "collaboration_id"
            ):
                crow = db.execute(
                    "SELECT parent_run_id FROM prompt_collaborations WHERE id = ?",
                    (run["collaboration_id"],),
                ).fetchone()
                if crow and crow["parent_run_id"]:
                    synth_parent_id = _as_int(crow["parent_run_id"])
        except Exception as exc:
            self._fail_run_exception(run, format_rpc_error(str(exc)[-2000:]))
        else:
            master_output_bytes = 0
            master_output_limit_exceeded = False
            master_native_tool_violation = False
            master_dynamic_call_count = 0
            master_dynamic_result_bytes = 0

            def on_update(u: dict[str, Any]) -> None:
                nonlocal tool_write_event_seen
                nonlocal master_output_bytes
                nonlocal master_output_limit_exceeded
                nonlocal master_native_tool_violation
                kind = u.get("sessionUpdate")
                if kind == "agent_message_chunk":
                    text = (u.get("content") or {}).get("text", "")
                    if text:
                        if session_mode == "master":
                            master_output_bytes += len(text.encode("utf-8"))
                            if (
                                master_output_bytes
                                > master_runtime.MASTER_MAX_TURN_OUTPUT_BYTES
                            ):
                                master_output_limit_exceeded = True
                                entry = self.active_runs.get(run_id)
                                if entry:
                                    entry[0].cancel(entry[1])
                                return
                        chunks.append(text)
                        with self.app.state.db_lock:
                            self.add_event(
                                run_id,
                                session_id,
                                project_id,
                                "message.delta",
                                {"text": text},
                            )
                            self._emit_collaboration_child_event(
                                "delta", run, "running", text
                            )
                            if synth_parent_id:
                                self.add_event(
                                    synth_parent_id,
                                    session_id,
                                    project_id,
                                    "message.delta",
                                    {"text": text},
                                )
                elif kind == "agent_thought_chunk":
                    text = (u.get("content") or {}).get("text", "")
                    if text:
                        with self.app.state.db_lock:
                            self.add_event(
                                run_id,
                                session_id,
                                project_id,
                                "reasoning.delta",
                                {"text": text},
                            )
                elif kind == "tool_call":
                    if session_mode == "master":
                        master_native_tool_violation = True
                        entry = self.active_runs.get(run_id)
                        if entry:
                            entry[0].cancel(entry[1])
                        with self.app.state.db_lock:
                            self.add_event(
                                run_id,
                                session_id,
                                None,
                                "approval.denied",
                                {
                                    "title": (
                                        u.get("title") or u.get("kind") or "native tool"
                                    ),
                                    "reason": "Master is chat-only",
                                },
                            )
                        return
                    # The ACP tool event is the write-journal trigger. The bounded
                    # before-snapshot lets us recover exact bytes even when a runner's
                    # event only names the tool rather than every path it will touch.
                    tool_write_event_seen = True
                    with self.app.state.db_lock:
                        self.add_event(
                            run_id,
                            session_id,
                            project_id,
                            "tool.start",
                            {
                                "id": u.get("toolCallId"),
                                "title": u.get("title") or u.get("kind") or "tool",
                            },
                        )
                elif kind == "tool_call_update" and u.get("status") in (
                    "completed",
                    "failed",
                ):
                    with self.app.state.db_lock:
                        self.add_event(
                            run_id,
                            session_id,
                            project_id,
                            "tool.complete",
                            {"id": u.get("toolCallId"), "status": u.get("status")},
                        )

            def on_permission(
                _acp_session_id: str,
                request_id: str,
                options: list,
                params: dict[str, Any],
            ) -> None:
                # Agent asked permission for a tool (run a command, edit files, …).
                tc = params.get("toolCall") or {}
                title = tc.get("title") or params.get("title") or "Permission required"
                if session_mode == "master":
                    entry = self.active_runs.get(run_id)
                    denied = bool(
                        entry
                        and hasattr(entry[0], "deny_permission")
                        and entry[0].deny_permission(request_id, options)
                    )
                    with self.app.state.db_lock:
                        self.add_event(
                            run_id,
                            session_id,
                            None,
                            "approval.denied",
                            {
                                "title": title,
                                "reason": "Master rejects every runner-native permission",
                                "delivered": denied,
                            },
                        )
                    return
                # Auto-approve (explicit opt-in): pick the allow option and resolve immediately,
                # logging an approval.auto event so the activity feed still shows what ran.
                if self._auto_approve_on(run_id):
                    allow = next(
                        (
                            o
                            for o in options
                            if o.get("kind") in ("allow_always", "allow_once")
                        ),
                        None,
                    )
                    allow = allow or (options[0] if options else None)
                    if allow and allow.get("optionId"):
                        with self.app.state.db_lock:
                            self.add_event(
                                run_id,
                                session_id,
                                project_id,
                                "approval.auto",
                                {"title": title},
                            )
                        self.resolve_permission(run_id, request_id, allow["optionId"])
                        return
                # Otherwise surface an interactive card; the user's pick comes back via
                # POST /api/runs/{id}/permission.
                with self.app.state.db_lock:
                    safe_options = [
                        {
                            "optionId": o.get("optionId"),
                            "name": o.get("name"),
                            "kind": o.get("kind"),
                        }
                        for o in options
                    ]
                    self.add_event(
                        run_id,
                        session_id,
                        project_id,
                        "approval.request",
                        {
                            "request_id": request_id,
                            "title": title,
                            "options": safe_options,
                        },
                    )
                    job = db.execute(
                        "SELECT job_id FROM sessions WHERE id = ?", (session_id,)
                    ).fetchone()
                    if job and job["job_id"]:
                        source_key = f"permission:{run_id}:{request_id}"
                        db.execute(
                            "INSERT INTO attention_items(kind, title, target_json, inline_ok, actions_json, status, source_key) "
                            "VALUES ('permission_job', ?, ?, 1, '[\"approve\",\"reject\"]', 'open', ?) "
                            "ON CONFLICT(source_key) DO UPDATE SET "
                            "title = excluded.title, target_json = excluded.target_json, "
                            "actions_json = excluded.actions_json, status = 'open', "
                            "resolved_at = NULL",
                            (
                                title,
                                json.dumps(
                                    {
                                        "view": "task",
                                        "job_id": job["job_id"],
                                        "run_id": run_id,
                                        "request_id": request_id,
                                        "options": safe_options,
                                    }
                                ),
                                source_key,
                            ),
                        )
                        attention = db.execute(
                            "SELECT id FROM attention_items WHERE source_key = ?",
                            (source_key,),
                        ).fetchone()
                        projection = getattr(self.app.state, "master_projection", None)
                        if projection is not None and attention is not None:
                            projection.safe_project_attention(int(attention["id"]))

            def on_dynamic_tool(name: str, arguments: Any) -> dict[str, Any]:
                nonlocal master_dynamic_call_count
                nonlocal master_dynamic_result_bytes
                master_dynamic_call_count += 1
                if (
                    master_dynamic_call_count
                    > master_runtime.MASTER_MAX_CALLS_PER_ROUND
                ):
                    result = {
                        "ok": False,
                        "tool": name or None,
                        "error": {
                            "code": "too_many_tool_calls",
                            "message": (
                                "Master emitted more than "
                                f"{master_runtime.MASTER_MAX_CALLS_PER_ROUND} "
                                "tool calls in one round"
                            ),
                        },
                    }
                elif (
                    name in {"delegate_tasks", "start_tasks", "create_attention"}
                    and master_dynamic_result_bytes + MASTER_TOOL_RESULT_BYTES
                    > master_runtime.MASTER_MAX_ROUND_RESULT_BYTES
                ):
                    result = {
                        "ok": False,
                        "tool": name or None,
                        "error": {
                            "code": "round_result_too_large",
                            "message": (
                                "Master tool results exceed the "
                                f"{master_runtime.MASTER_MAX_ROUND_RESULT_BYTES}"
                                "-byte round limit"
                            ),
                        },
                    }
                else:
                    with self.app.state.db_lock:
                        result = master_runtime.execute_master_tool_call(
                            self.app,
                            db,
                            run,
                            name,
                            arguments,
                        )
                    encoded = json.dumps(
                        result,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    if (
                        master_dynamic_result_bytes + len(encoded)
                        > master_runtime.MASTER_MAX_ROUND_RESULT_BYTES
                    ):
                        result = {
                            "ok": False,
                            "tool": name or None,
                            "error": {
                                "code": "round_result_too_large",
                                "message": (
                                    "Master tool results exceed the "
                                    f"{master_runtime.MASTER_MAX_ROUND_RESULT_BYTES}"
                                    "-byte round limit"
                                ),
                            },
                        }
                    else:
                        master_dynamic_result_bytes += len(encoded)
                result_json = json.dumps(
                    result,
                    ensure_ascii=False,
                    indent=2,
                )
                with self.app.state.db_lock:
                    db.execute(
                        "INSERT INTO messages("
                        "session_id, role, content, author, run_id"
                        ") VALUES (?, 'system', ?, 'Proxima', ?)",
                        (
                            session_id,
                            "Master tool result:\n```json\n" + result_json + "\n```",
                            run_id,
                        ),
                    )
                    message_id = _as_int(
                        db.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
                    )
                    master_focus.stamp_message_for_run(
                        db, message_id=message_id, run_id=run_id
                    )
                    db.execute(
                        "UPDATE sessions SET updated_at = CURRENT_TIMESTAMP "
                        "WHERE id = ?",
                        (session_id,),
                    )
                return result

            try:
                if project_activity_lease is not None and getattr(
                    self.app.state.acp_manager,
                    "supports_activity_guardian",
                    False,
                ):
                    guarded_runner_key = (
                        spec,
                        hermes_home,
                        cwd,
                        codex_master,
                        str(run_id),
                    )
                await self.prompting.refresh_credentials_if_needed(
                    cfg,
                    spec,
                    hermes_home,
                    cwd,
                    master_chat_only=codex_master,
                )
                required_skills = (
                    ()
                    if session_mode == "master"
                    else required_skills_for_run(
                        db,
                        session_id,
                        run if isinstance(run, dict) else None,
                    )
                )
                fixed_code_graph_path = None
                if (
                    session_mode != "master"
                    and is_job
                    and jrow
                    and jrow["target_kind"] == "code"
                ):
                    try:
                        area_row = db.execute(
                            "SELECT j.target_area_id, p.slug, p.owner_user_id "
                            "FROM jobs j JOIN projects p ON p.id = j.project_id "
                            "WHERE j.id = ?",
                            (jrow["job_id"],),
                        ).fetchone()
                        if area_row and area_row["target_area_id"] is not None:
                            scope = self.app.state.graph_context.resolve_scope(
                                owner_user_id=int(area_row["owner_user_id"]),
                                container_slug=str(area_row["slug"]),
                                kind="code",
                                area_id=int(area_row["target_area_id"]),
                                create_output=True,
                            )
                            fixed_code_graph_path = str(scope.graph_path)
                    except Exception:
                        logging.getLogger("proxima.worker").exception(
                            "Code graph MCP scope resolve failed (non-fatal)"
                        )
                self.prompting.reapply_capabilities(
                    cfg,
                    spec,
                    hermes_home,
                    run.get("profile_id"),
                    required_skill_ids=required_skills,
                    require_explicit_empty=session_mode == "master",
                    fixed_code_graph_path=fixed_code_graph_path,
                )
                (
                    proc,
                    acp_sid,
                    fresh_session,
                ) = await self.prompting.load_or_create_agent_session(
                    run_id,
                    session_id,
                    spec,
                    hermes_home,
                    cwd,
                    self.active_runs,
                    master_dynamic_tools=master_tool_specs,
                    activity_lease=project_activity_lease,
                    activity_scope=(
                        str(run_id) if project_activity_lease is not None else None
                    ),
                )
                hb_task = asyncio.create_task(
                    self._heartbeat(
                        run_id, float(cfg.get("run_heartbeat_seconds") or 10)
                    )
                )
                # Per-turn quota: the in-app setting wins (DB-backed, so it applies on
                # every entrypoint), config/env is the fallback. Read per run so a
                # settings change takes effect without a restart.
                timeout = app_settings.get_run_timeout_seconds(db, cfg)
                # Session kind is authoritative: a design session's runs are always framed as
                # design server-side, so a message that reaches it by any path is handled as a
                # design edit — never misread as a generic request (defense behind the UI gating).
                # Cancel-during-setup guard: a cancel that arrived while we were spawning /
                # loading the agent already flipped runs.status='cancelled'. The post-prompt
                # check below would only catch it AFTER the agent ran a full turn of real
                # work — bail here so the cancel actually short-circuits before the prompt.
                if (
                    db.execute(
                        "SELECT status FROM runs WHERE id = ?", (run_id,)
                    ).fetchone()["status"]
                    == "cancelled"
                ):
                    return
                if str(run.get("kind", "")).startswith("collab_"):
                    with self.app.state.db_lock:
                        self._emit_collaboration_child_event("started", run, "running")
                if str(run.get("kind", "")).startswith("message_review"):
                    with self.app.state.db_lock:
                        db.execute(
                            "UPDATE message_reviews SET status = 'running', updated_at = CURRENT_TIMESTAMP WHERE run_id = ?",
                            (run_id,),
                        )
                        row = db.execute(
                            "SELECT * FROM message_reviews WHERE run_id = ?", (run_id,)
                        ).fetchone()
                        if row:
                            self.add_event(
                                run_id,
                                session_id,
                                project_id,
                                "message_review.started",
                                {"review": review_payload(row)},
                            )
                prompt_text = self.prompting.build_prompt_text(
                    run,
                    session_id,
                    project_name,
                    project_slug,
                    project_layout,
                    is_job,
                    is_build,
                    jrow,
                    session_mode,
                    fresh_session,
                )
                if codex_master:
                    prompt_text += (
                        "\n\n# Master tool protocol\n\n"
                        "Use only the native Proxima product tools exposed to this "
                        "turn. Do not emit XML or proxima-tool tags. You have no "
                        "shell, files, browser, skills, MCP, plugins, subagents, "
                        "execution environment, or permission escalation."
                    )
                vision_fallback = project_ops
                if (
                    project_container is not None
                    and project_ops is not None
                    and Path(cwd).resolve() == project_ops
                ):
                    vision_fallback = project_container
                prompt_text, vision_images = extract_vision_images(
                    prompt_text,
                    cwd,
                    vision_fallback,
                )
                run_start_ts = time.time()
                try:
                    if codex_master:
                        stop_reason = await proc.prompt(
                            acp_sid,
                            prompt_text,
                            on_update,
                            on_permission=on_permission,
                            timeout=timeout,
                            images=vision_images,
                            on_dynamic_tool=on_dynamic_tool,
                        )
                    else:
                        stop_reason = await proc.prompt(
                            acp_sid,
                            prompt_text,
                            on_update,
                            on_permission=on_permission,
                            timeout=timeout,
                            images=vision_images,
                        )
                except Exception as exc:
                    if not self._is_recoverable_agent_history_error(exc):
                        raise
                    proc, acp_sid = await self.prompting.reset_agent_session(
                        run_id,
                        session_id,
                        spec,
                        hermes_home,
                        cwd,
                        acp_sid,
                        self.active_runs,
                        str(exc),
                        master_dynamic_tools=master_tool_specs,
                        activity_lease=project_activity_lease,
                        activity_scope=(
                            str(run_id) if project_activity_lease is not None else None
                        ),
                    )
                    fresh_session = True
                    prompt_text = self.prompting.build_prompt_text(
                        run,
                        session_id,
                        project_name,
                        project_slug,
                        project_layout,
                        is_job,
                        is_build,
                        jrow,
                        session_mode,
                        True,
                    )
                    if codex_master:
                        prompt_text += (
                            "\n\n# Master tool protocol\n\n"
                            "Use only the native Proxima product tools exposed to "
                            "this turn. Do not emit XML or proxima-tool tags."
                        )
                    prompt_text, vision_images = extract_vision_images(
                        prompt_text,
                        cwd,
                        vision_fallback,
                    )
                    chunks.clear()
                    if codex_master:
                        stop_reason = await proc.prompt(
                            acp_sid,
                            prompt_text,
                            on_update,
                            on_permission=on_permission,
                            timeout=timeout,
                            images=vision_images,
                            on_dynamic_tool=on_dynamic_tool,
                        )
                    else:
                        stop_reason = await proc.prompt(
                            acp_sid,
                            prompt_text,
                            on_update,
                            on_permission=on_permission,
                            timeout=timeout,
                            images=vision_images,
                        )

                if master_output_limit_exceeded:
                    raise RuntimeError(
                        "master_output_too_large: Master turn exceeded the "
                        f"{master_runtime.MASTER_MAX_TURN_OUTPUT_BYTES}-byte output limit"
                    )
                if master_native_tool_violation:
                    raise RuntimeError(
                        "master_native_tool_denied: Master runner attempted a native tool"
                    )

                status_row = db.execute(
                    "SELECT status FROM runs WHERE id = ?", (run_id,)
                ).fetchone()
                if status_row and status_row["status"] == "cancelled":
                    return
                answer = "".join(chunks).strip()
                if not answer:
                    # Empty output usually means the agent hit an error (auth, rate
                    # limit, refusal) — surface the real reason instead of a blank
                    # "no output" so it's diagnosable.
                    detail = (
                        proc.recent_stderr() if hasattr(proc, "recent_stderr") else ""
                    )
                    answer = f"Agent produced no output (stop reason: {stop_reason})."
                    if detail:
                        answer += f"\n\nAgent error log:\n```\n{detail}\n```"
                    if str(run.get("kind") or "") == GRAPH_NODE_RUN_KIND:
                        # Graph nodes speak typed envelopes, not sentinel strings:
                        # the empty reply becomes a structured failure the graph
                        # advancer disposes of (fail node, pause the plan).
                        answer += "\n\n" + render_envelope(
                            Envelope(
                                outcome="failed",
                                summary=f"no output (stop reason: {stop_reason})",
                            )
                        )
                if self._complete_message_review(run, answer, stop_reason):
                    return
                if self._complete_collaboration_run(run, answer, stop_reason):
                    return
                if self.drafts.handle_draft_run(
                    run, answer, stop_reason, self.add_event
                ):
                    return
                # Strip before save + auto-title so main chat and sidebar titles keep
                # the real answer, not Pi's version/skills banner.
                answer = strip_runner_preamble(answer)
                output_links = self.outputs.output_links_for_project(
                    project_id, run_start_ts
                )
                trow = self.outputs.save_assistant_message(
                    run_id,
                    session_id,
                    project_id,
                    answer,
                    self._agent_name(run_id),
                    output_links,
                    self.add_event,
                )
                if (
                    tool_write_event_seen
                    and turn_before is not None
                    and turn_root is not None
                ):
                    try:
                        message = db.execute(
                            "SELECT id FROM messages WHERE run_id = ? AND role = 'assistant' ORDER BY id DESC LIMIT 1",
                            (run_id,),
                        ).fetchone()
                        if message:
                            turn_restore.record_journal(
                                db,
                                message_id=_as_int(message["id"]),
                                session_id=session_id,
                                root=turn_root,
                                before=turn_before,
                                root_semantics=turn_restore.ROOT_CONTAINER_VIRTUAL_V2,
                            )
                    except Exception:
                        logging.getLogger("proxima.worker").exception(
                            "turn restore journal failed (non-fatal)"
                        )
                try:
                    if not codex_master:
                        master_runtime.handle_master_response(self.app, db, run, answer)
                except Exception:
                    logging.getLogger("proxima.worker").exception(
                        "Master product tool handling failed (non-fatal)"
                    )
                # Auto-name the chat from a ≤3-word recap on the first exchange (chats
                # only). Done BEFORE run.completed so the sidebar shows the recap as soon
                # as the run leaves the active set. Best-effort; never fails the run.
                try:
                    is_task = bool(trow and trow["job_id"])
                    trow_title = db.execute(
                        "SELECT title, manual_title FROM sessions WHERE id = ?",
                        (session_id,),
                    ).fetchone()
                    is_design = bool(
                        trow_title
                        and (trow_title["title"] or "").startswith("Design: ")
                    )
                    account = db.execute(
                        "SELECT COUNT(*) AS c FROM messages WHERE session_id = ? AND role = 'assistant'",
                        (session_id,),
                    ).fetchone()["c"]
                    # Skip iterate/test chats (is_build): their '⚙ <workflow>' title is
                    # their identity in the Workflows panel — auto-titling would erase it.
                    if (
                        not is_task
                        and not is_design
                        and not is_build
                        and not (trow_title and trow_title["manual_title"])
                        and account == 1
                    ):
                        title_before = trow_title["title"] if trow_title else ""
                        title = await self._generate_title(
                            proc, cwd, run["prompt"], answer
                        )
                        if title:
                            with self.app.state.db_lock:
                                db.execute(
                                    "UPDATE sessions SET title = ?, updated_at = CURRENT_TIMESTAMP "
                                    "WHERE id = ? AND title = ? AND manual_title = 0",
                                    (title, session_id, title_before),
                                )
                except Exception:
                    logging.getLogger("proxima.worker").exception(
                        "auto-title failed (non-fatal)"
                    )
                # Re-catalog the wiki in case the agent wrote/updated notes this run, so
                # the next session's preamble reflects the new knowledge. The write
                # target is the project's own detected wiki (adaptive memory writes,
                # prune C5); the seam is None when the per-project toggle is off.
                try:
                    memory_wiki = (
                        project_layout.wiki_memory_write_root()
                        if project_layout is not None
                        else None
                    )
                    if memory_wiki is not None and memory_wiki.is_dir():
                        wiki_memory.rebuild_index(memory_wiki)
                except Exception:
                    logging.getLogger("proxima.worker").exception(
                        "wiki index rebuild failed (non-fatal)"
                    )
                # Finalize atomically: only complete a run that's still 'running'. If the
                # user cancelled during the post-prompt awaits (auto-title can take ~30s),
                # the cancel set status='cancelled' — don't resurrect it to 'completed',
                # and crucially don't advance the goal/job loop (which would keep the agent
                # working after the user pressed Cancel).
                with self.app.state.db_lock:
                    completed = (
                        db.execute(
                            "UPDATE runs SET status = 'completed', finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'",
                            (run_id,),
                        ).rowcount
                        > 0
                    )
                    if completed:
                        self.add_event(
                            run_id,
                            session_id,
                            project_id,
                            "run.completed",
                            {"stop_reason": stop_reason},
                        )
                if not completed:
                    return  # cancelled mid-window — stop here; do not advance goal/job
                # Autonomous goal loop: enqueue the next turn or finish the goal. Best-effort.
                try:
                    self._advance_goal(run, answer)
                except Exception:
                    logging.getLogger("proxima.worker").exception(
                        "goal advance failed (non-fatal)"
                    )
                # Workflow job: record this step's output and enqueue the next (or finish). Best-effort.
                try:
                    self._advance_job(run, answer)
                except Exception:
                    logging.getLogger("proxima.worker").exception(
                        "job advance failed (non-fatal)"
                    )
                # Layer 1: append a one-line memory-log entry for this turn. Best-effort —
                # a logging failure must never fail the user's actual run.
                if answer and not answer.startswith("Agent produced no output"):
                    try:
                        await self._write_auto_log(run, proc, acp_sid)
                    except Exception:
                        logging.getLogger("proxima.worker").exception(
                            "auto-log failed (non-fatal)"
                        )
            except asyncio.CancelledError as _exc:
                # Graceful shutdown: close the run cleanly (salvaging streamed text)
                # instead of leaving it orphaned in 'running'.
                self._fail_interrupted(
                    run_id, session_id, project_id, "Interrupted by server shutdown"
                )
                raise
            except asyncio.TimeoutError as _exc:
                # Abort the agent's turn so it stops working in the background and the
                # next message isn't "queued for the next turn" against a busy session.
                # session/cancel is best-effort and a turn wedged inside a blocking
                # tool call can't process it, so also recycle (kill) the cached agent
                # process — otherwise the wedged session is reused and every later
                # message in this project returns "Queued for the next turn".
                entry = self.active_runs.get(run_id)
                if entry:
                    try:
                        entry[0].cancel(entry[1])
                    except Exception:
                        pass
                try:
                    if guarded_runner_key is not None:
                        # Guarded runs are cached under their per-run
                        # cache_scope; recycle with the exact same key or the
                        # pop misses and the wedged process stays cached.
                        (
                            guarded_spec,
                            guarded_home,
                            guarded_cwd,
                            guarded_master,
                            guarded_scope,
                        ) = guarded_runner_key
                        await self.app.state.acp_manager.recycle(
                            guarded_spec,
                            guarded_home,
                            guarded_cwd,
                            master_chat_only=guarded_master,
                            cache_scope=guarded_scope,
                        )
                    elif codex_master:
                        await self.app.state.acp_manager.recycle(
                            spec,
                            hermes_home,
                            cwd,
                            master_chat_only=True,
                        )
                    else:
                        await self.app.state.acp_manager.recycle(spec, hermes_home, cwd)
                except Exception:
                    logging.getLogger("proxima.worker").exception(
                        "failed to recycle agent process after timeout"
                    )
                reason = f"{spec.display_name} runner timed out"
                with self.app.state.db_lock:
                    failed = (
                        db.execute(
                            "UPDATE runs SET status = 'failed', error = ?, finished_at = CURRENT_TIMESTAMP WHERE id = ? AND status = 'running'",
                            (reason, run_id),
                        ).rowcount
                        > 0
                    )
                    if not failed:
                        return
                    if str(run.get("kind", "")).startswith("message_review"):
                        self._fail_message_review(
                            run_id, session_id, project_id, reason
                        )
                        return
                    if str(run.get("kind", "")).startswith("collab_"):
                        self._fail_collaboration_run(
                            run_id, session_id, project_id, reason
                        )
                        return
                    salvaged = strip_runner_preamble(self._reconstruct_text(run_id))
                    if salvaged:
                        db.execute(
                            "INSERT INTO messages(session_id, role, content, author, run_id) VALUES (?, 'assistant', ?, ?, ?)",
                            (session_id, salvaged, self._agent_name(run_id), run_id),
                        )
                    # Phase-1 slice 5 (T5): a job turn that hits the quota is resumed,
                    # not abandoned - a continuation run is enqueued in the SAME
                    # session (context carries via the persistent ACP session) and,
                    # for repo jobs, the same worktree (cwd binds to the job). At the
                    # cap: honest stop - the job fails loudly with a plain-language
                    # reason and the plan pauses for review, never a silent stall.
                    outcome = self._continue_after_timeout(run)
                    if outcome.get("run_id"):
                        reason = (
                            f"{spec.display_name} runner timed out after {timeout}s - "
                            f"auto-continuing ({outcome['continuation']}/{outcome['limit']})"
                        )
                        db.execute(
                            "UPDATE runs SET error = ? WHERE id = ?", (reason, run_id)
                        )
                        self.add_event(
                            run_id,
                            session_id,
                            project_id,
                            "run.failed",
                            {
                                "error": reason,
                                "continued_by_run_id": outcome["run_id"],
                                "continuation": outcome["continuation"],
                                "continuation_limit": outcome["limit"],
                            },
                        )
                        return  # the job stays running; the continuation picks the work up
                    if outcome.get("capped"):
                        reason = (
                            f"Stopped: this job kept hitting the {timeout}s turn limit and has used "
                            f"all {outcome['limit']} automatic continuations. The work done so far is "
                            "saved (conversation context and file changes persist). Review the job, "
                            "then split it into smaller jobs or raise the turn quota in Settings "
                            "and restart it."
                        )
                        db.execute(
                            "UPDATE runs SET error = ? WHERE id = ?", (reason, run_id)
                        )
                    self.add_event(
                        run_id, session_id, project_id, "run.failed", {"error": reason}
                    )
                self._fail_job(session_id, reason, run_id)
                if outcome.get("capped"):
                    # Slice 12 (T10 'confused' rung): the honest stop above is also a
                    # satpam escalation record, so the cap surfaces as an owner-facing
                    # card, not just a failed run. Fail-quiet inside.
                    self.satpam.record_cap_escalation(
                        run, _as_int(outcome["limit"]), _as_int(timeout)
                    )
            except Exception as exc:
                detail = format_rpc_error(str(exc)[-2000:])
                self._fail_run_exception(run, detail)
        finally:
            recycle_verified = True
            recycle_tree = None
            recycle_error: BaseException | None = None
            if guarded_runner_key is not None:
                (
                    guarded_spec,
                    guarded_home,
                    guarded_cwd,
                    guarded_master,
                    guarded_scope,
                ) = guarded_runner_key
                try:
                    recycle_tree = await self.app.state.acp_manager.recycle(
                        guarded_spec,
                        guarded_home,
                        guarded_cwd,
                        master_chat_only=guarded_master,
                        cache_scope=guarded_scope,
                    )
                except BaseException as exc:
                    recycle_verified = False
                    recycle_error = exc
                    recycle_tree = getattr(exc, "writer_tree", None)
                    if recycle_tree is None:
                        try:
                            from .container_activity import GuardedWriterTree

                            recycle_tree = GuardedWriterTree.bind(
                                project_activity_lease,
                            )
                        except Exception:
                            recycle_tree = None
                    if isinstance(exc, Exception):
                        logging.getLogger("proxima.worker").exception(
                            "failed to recycle activity-guarded runner for %s",
                            guarded_cwd,
                        )
                    else:
                        logging.getLogger("proxima.worker").warning(
                            "recycle interrupted for activity-guarded runner %s",
                            guarded_cwd,
                        )
            if project_activity_lease is not None:
                if recycle_verified and not getattr(
                    project_activity_lease,
                    "_retained_for_writer_tree",
                    False,
                ):
                    project_activity_lease.release()
                elif not recycle_verified:
                    from .container_activity import retain_activity_lease

                    retain_activity_lease(
                        project_activity_lease,
                        tree=recycle_tree,
                    )
            if hb_task:
                hb_task.cancel()
                with suppress(asyncio.CancelledError):
                    await hb_task
            self.active_runs.pop(run_id, None)
            # If the runner rotated its OAuth token during this run, that new
            # (single-use) pair only exists in this profile home. Publish it to
            # the host so sibling profiles pick it up instead of replaying the
            # burnt one. Fail-quiet inside.
            if credential_target is not None:
                self.prompting.publish_credentials_after_run(
                    cfg, credential_target[0], credential_target[1]
                )
            # The terminal run is the only point at which a pending Focus may
            # become current.  Re-checking durable run state makes restart and
            # retry races deterministic.
            try:
                with self.app.state.db_lock:
                    mode = db.execute(
                        "SELECT s.mode FROM runs r JOIN sessions s ON s.id = r.session_id WHERE r.id = ?",
                        (run_id,),
                    ).fetchone()
                    if mode and mode["mode"] == "master":
                        changed = master_focus.apply_pending_if_idle(
                            db, master_session_id=session_id
                        )
                        if changed:
                            self.app.state.hub.notify(session_id)
            except Exception:
                logging.getLogger("proxima.worker").exception(
                    "pending Master Focus apply failed"
                )
            if recycle_error is not None and not isinstance(recycle_error, Exception):
                raise recycle_error

    def cancel(self, run_id: int) -> None:
        """User-cancel of a live run: session/cancel AND a process recycle.

        session/cancel is fire-and-forget and a turn wedged inside a blocking
        tool call can't process it, so the cached process is recycled (killed)
        too — same mechanism as the timeout recycle — guaranteeing the agent
        actually stops and the next run in this session doesn't reuse a busy
        process.
        """
        entry = self.active_runs.get(run_id)
        if not entry:
            return
        entry[0].cancel(entry[1])
        key = entry[2] if len(entry) > 2 else None
        if key is None:
            return
        spec, hermes_home, cwd, master_chat_only, cache_scope = key

        async def _recycle() -> None:
            try:
                await self.app.state.acp_manager.recycle(
                    spec,
                    hermes_home,
                    cwd,
                    master_chat_only=master_chat_only,
                    cache_scope=cache_scope,
                )
            except Exception:
                logging.getLogger("proxima.worker").exception(
                    "failed to recycle agent process after cancel"
                )

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            running.create_task(_recycle())
            return
        # Called from a request thread: hand the recycle to the worker loop.
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(loop.create_task, _recycle())

    def _auto_approve_on(self, run_id: int) -> bool:
        """Resolve auto-approval from the durable run and Task policy.

        Master itself always denies. Master-created Tasks retain their guarded
        or autonomous execution policy. Ordinary runs continue to honor the
        owner's install-wide toggle. Lookup failure is fail-closed.
        """
        try:
            with self.app.state.db_lock:
                row = self.app.state.worker_db.execute(
                    "SELECT s.mode, j.origin_master_session_id, j.input FROM runs r "
                    "JOIN sessions s ON s.id = r.session_id "
                    "LEFT JOIN jobs j ON j.id = s.job_id WHERE r.id = ?",
                    (run_id,),
                ).fetchone()
                if row and row["mode"] == "master":
                    return False
                if row and row["origin_master_session_id"] is not None:
                    try:
                        task_input = json.loads(row["input"] or "{}")
                    except (TypeError, ValueError):
                        return False
                    return task_input.get("execution_policy") == "autonomous"
                return (
                    app_settings.get_setting(
                        self.app.state.worker_db, "auto_approve_permissions", "0"
                    )
                    == "1"
                )
        except Exception:
            return False

    def resolve_permission(self, run_id: int, request_id: str, option_id: str) -> bool:
        entry = self.active_runs.get(run_id)
        if not entry:
            return False
        proc = entry[0]
        resolved = bool(proc.resolve_permission(request_id, option_id))
        if resolved:
            with self.app.state.db_lock:
                self.app.state.worker_db.execute(
                    "UPDATE attention_items SET status = 'resolved', resolved_at = CURRENT_TIMESTAMP "
                    "WHERE source_key = ? AND status = 'open'",
                    (f"permission:{run_id}:{request_id}",),
                )
        return resolved
