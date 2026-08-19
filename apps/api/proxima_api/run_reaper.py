"""Watchdog/reaper helpers for RunWorker.

RunReaper owns stale-run/stale-job cleanup paths. It reaches shared state through
app.state, like RunWorker, but delegates terminal run failure back to the worker
so output salvage and event emission stay centralized.
"""
from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from .auth import iso_now


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"expected integer-compatible value, got {value!r}") from exc


def _json_array(value: Any) -> list[Any]:
    try:
        decoded = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("expected a JSON array") from exc
    if not isinstance(decoded, list):
        raise ValueError("expected a JSON array")
    return decoded


class RunReaper:
    def __init__(self, app: Any, fail_interrupted: Callable[[int, int, int | None, str], None]) -> None:
        self.app = app
        self._fail_interrupted = fail_interrupted

    def _actively_running(self) -> set[int]:
        """Run ids THIS worker is still executing (a live asyncio task). A stale
        heartbeat on one of these means the loop is busy/slow, NOT that the run
        died — reaping it would kill a live run mid-flight. Only runs with no live
        task (orphaned by a crash/restart) are genuine reap targets."""
        worker = getattr(self.app.state, "worker", None)
        if worker is None:
            return set()
        return {rid for rid, task in list(worker.run_tasks.items()) if not task.done()}

    def reap_stale_runs(self, stale_seconds: int) -> None:
        """Mark runs whose worker stopped checking in (crash without a clean
        restart) as failed — the watchdog for hangs. Skips runs this worker is
        still actively executing so a busy event loop can't false-positive them."""
        db = self.app.state.worker_db
        alive = self._actively_running()
        modifier = f"-{_as_int(stale_seconds)} seconds"
        with self.app.state.db_lock:
            stale = db.execute(
                "SELECT id, session_id, project_id FROM runs WHERE status = 'running' "
                "AND (heartbeat_at IS NULL OR heartbeat_at < datetime('now', ?))",
                (modifier,),
            ).fetchall()
            rows = [dict(r) for r in stale if r["id"] not in alive]
        for r in rows:
            self._fail_interrupted(r["id"], r["session_id"], r["project_id"], "Run stalled (no heartbeat)")

    def reap_stale_run_blockers(self, stale_seconds: int) -> int:
        """Fail stale running runs that are blocking a queued turn in the same session.
        Skips runs this worker is still executing (alive but slow) — the queue waits
        rather than killing a live run."""
        db = self.app.state.worker_db
        alive = self._actively_running()
        modifier = f"-{_as_int(stale_seconds)} seconds"
        with self.app.state.db_lock:
            stale = db.execute(
                """
                SELECT r.id, r.session_id, r.project_id FROM runs r
                WHERE r.status = 'running'
                  AND (r.heartbeat_at IS NULL OR r.heartbeat_at < datetime('now', ?))
                  AND EXISTS (
                    SELECT 1 FROM runs q
                    WHERE q.session_id = r.session_id
                      AND q.status = 'queued'
                  )
                """,
                (modifier,),
            ).fetchall()
            rows = [dict(r) for r in stale if r["id"] not in alive]
        for r in rows:
            self._fail_interrupted(r["id"], r["session_id"], r["project_id"], "Run stalled (no heartbeat)")
        return len(rows)

    def mark_job_failed(self, job: sqlite3.Row | dict[str, Any], error: str) -> int:
        """Mark a running job and its current step failed. Caller holds db_lock."""
        db = self.app.state.worker_db
        steps = _json_array(job["steps_state"])
        idx = _as_int(job["current_step_idx"])
        if 0 <= idx < len(steps) and steps[idx].get("status") not in {"done", "failed"}:
            steps[idx]["status"] = "failed"
            steps[idx]["error"] = (error or "")[:500]
            steps[idx]["finished_at"] = iso_now()
        cur = db.execute(
            "UPDATE jobs SET status='failed', steps_state=?, finished_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='running'",
            (json.dumps(steps), job["id"]),
        )
        return cur.rowcount or 0

    def mark_graph_job_failed(self, job: sqlite3.Row | dict[str, Any], error: str) -> int:
        """Mark a running graph job and its unfinished nodes failed. Caller holds db_lock."""
        db = self.app.state.worker_db
        cur = db.execute(
            "UPDATE jobs SET status='failed', finished_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP WHERE id=? AND status='running' AND engine='graph'",
            (job["id"],),
        )
        if cur.rowcount:
            db.execute(
                "UPDATE node_states SET status='failed', error=?, "
                "finished_at=CURRENT_TIMESTAMP, updated_at=CURRENT_TIMESTAMP "
                "WHERE job_id=? AND status NOT IN ('done', 'failed')",
                ((error or "")[:500], job["id"]),
            )
        return cur.rowcount or 0

    def reap_orphaned_jobs(self) -> int:
        """Fail running jobs that no longer have a queued/running run to advance them."""
        db = self.app.state.worker_db
        with self.app.state.db_lock:
            rows = db.execute(
                """
                SELECT * FROM jobs j
                WHERE j.status = 'running'
                  AND COALESCE(j.engine, 'linear') = 'linear'
                  AND NOT EXISTS (
                    SELECT 1 FROM runs r
                    WHERE r.session_id = j.session_id
                      AND r.status IN ('queued', 'running')
                  )
                """
            ).fetchall()
            failed = 0
            for job in rows:
                failed += self.mark_job_failed(job, "Job stalled (no active run)")
            # Graph equivalent: a graph job's runs live on its per-node
            # sessions, never on jobs.session_id. A running graph job with no
            # active run on ANY of its sessions can never advance (node runs
            # that die mid-flight already fail their node via fail_run, so
            # reaching this sweep means the job stranded without one). Nodes
            # parked in 'review' are waiting on the owner, not orphaned.
            graph_rows = db.execute(
                """
                SELECT * FROM jobs j
                WHERE j.status = 'running'
                  AND j.engine = 'graph'
                  AND NOT EXISTS (
                    SELECT 1 FROM runs r
                    JOIN sessions s ON s.id = r.session_id
                    WHERE s.job_id = j.id
                      AND r.status IN ('queued', 'running')
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM node_states ns
                    WHERE ns.job_id = j.id AND ns.status = 'review'
                  )
                """
            ).fetchall()
            for job in graph_rows:
                failed += self.mark_graph_job_failed(job, "Job stalled (no active run)")
            return failed
