from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from proxima_api.db import (
    _SCHEMA_INDEX_STATEMENTS,
    _SCHEMA_TRIGGER_STATEMENTS,
    SCHEMA,
    SCHEMA_TABLES,
    connect,
    init_db,
)
from proxima_api.master_persistence import MasterPersistenceError
from proxima_api.migrations import (
    MIGRATIONS,
    _convert_script_nodes_to_agent,
    current_version,
    run_migrations,
)


def _add_foo(conn):
    conn.execute("CREATE TABLE foo (id INTEGER PRIMARY KEY, note TEXT)")


def _add_users_nickname(conn):
    conn.execute("ALTER TABLE users ADD COLUMN nickname TEXT")


def test_migrations_upgrade_pre_alpha_jobs_to_neutral_master_origin(tmp_path: Path):
    conn = connect(tmp_path / "pre-alpha.db")
    legacy_schema = SCHEMA.replace(
        "  origin_master_session_id INTEGER REFERENCES sessions(id) ON DELETE SET NULL,\n",
        "",
    )
    conn.executescript(legacy_schema)

    init_db(conn)
    run_migrations(conn, str(tmp_path / "pre-alpha.db"))

    columns = {row[1] for row in conn.execute("PRAGMA table_info(jobs)")}
    indexes = {row[1] for row in conn.execute("PRAGMA index_list(jobs)")}
    assert "origin_master_session_id" in columns
    assert "alpha_session_id" not in columns
    assert "idx_jobs_origin_master" in indexes


def test_no_pending_is_noop_but_creates_tracking_table(tmp_path: Path):
    conn = connect(tmp_path / "h.db")
    assert run_migrations(conn, str(tmp_path / "h.db"), migrations=[]) == []
    # tracking table exists, version 0
    assert current_version(conn) == 0


def test_init_db_adds_project_path_identity_to_existing_schema(tmp_path: Path):
    conn = connect(tmp_path / "legacy-projects.db")
    legacy_schema = SCHEMA.replace("  path_identity TEXT,\n", "")
    conn.executescript(legacy_schema)
    project_path = tmp_path / "legacy-project"
    project_path.mkdir()
    user_id = conn.execute(
        "INSERT INTO users(username, os_user) VALUES ('owner', 'owner')"
    ).lastrowid
    project_id = conn.execute(
        "INSERT INTO projects(slug, name, path, owner_user_id) "
        "VALUES ('legacy', 'Legacy', ?, ?)",
        (str(project_path), user_id),
    ).lastrowid

    init_db(conn)

    assert "path_identity" in {
        row[1] for row in conn.execute("PRAGMA table_info(projects)")
    }
    identity = conn.execute(
        "SELECT path_identity FROM projects WHERE id = ?",
        (project_id,),
    ).fetchone()["path_identity"]
    assert identity.startswith(("posix:", "windows:"))


def test_init_db_marks_unreachable_legacy_project_identity_unavailable(
    tmp_path: Path,
):
    conn = connect(tmp_path / "missing-legacy-project.db")
    legacy_schema = SCHEMA.replace("  path_identity TEXT,\n", "")
    conn.executescript(legacy_schema)
    user_id = conn.execute(
        "INSERT INTO users(username, os_user) VALUES ('owner', 'owner')"
    ).lastrowid
    project_id = conn.execute(
        "INSERT INTO projects(slug, name, path, owner_user_id) "
        "VALUES ('missing', 'Missing', ?, ?)",
        (str(tmp_path / "missing"), user_id),
    ).lastrowid

    init_db(conn)

    identity = conn.execute(
        "SELECT path_identity FROM projects WHERE id = ?",
        (project_id,),
    ).fetchone()["path_identity"]
    assert identity.startswith("unavailable:")


def test_v43_adds_safe_update_projection_once_to_pre_v43_schema(tmp_path: Path):
    # v43 stays in the append-only migration history even though v57 drops the
    # table again (the safe-updater stack was deleted, prune A1): recorded
    # upgrade chains must replay unchanged on databases that lived through v43.
    db_path = tmp_path / "schema-42.db"
    conn = connect(db_path)
    init_db(conn)
    through_v43 = [migration for migration in MIGRATIONS if migration[0] <= 43]
    run_migrations(conn, str(db_path), migrations=through_v43)
    conn.execute("DROP TABLE self_update_runs")
    conn.execute("DELETE FROM schema_migrations WHERE version = 43")

    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v43,
    ) == [43]
    assert (
        run_migrations(
            conn,
            str(db_path),
            migrations=through_v43,
        )
        == []
    )
    assert current_version(conn) == 43
    assert {row[1] for row in conn.execute("PRAGMA table_info(self_update_runs)")} == {
        "id",
        "origin_job_id",
        "base_commit",
        "candidate_commit",
        "previous_release_id",
        "candidate_release_id",
        "previous_schema_version",
        "candidate_schema_version",
        "phase",
        "status",
        "journal_digest",
        "journal_ref",
        "evidence_summary",
        "failure_class",
        "rollback_status",
        "created_at",
        "updated_at",
    }
    assert {row[1] for row in conn.execute("PRAGMA index_list(self_update_runs)")} == {
        "idx_self_update_runs_status",
        "sqlite_autoindex_self_update_runs_1",
    }
    assert [
        row[2] for row in conn.execute("PRAGMA index_info(idx_self_update_runs_status)")
    ] == ["status", "created_at"]


def test_v57_drops_the_dead_safe_update_projection(tmp_path: Path):
    db_path = tmp_path / "schema-56.db"
    conn = connect(db_path)
    init_db(conn)
    through_v56 = [migration for migration in MIGRATIONS if migration[0] <= 56]
    run_migrations(conn, str(db_path), migrations=through_v56)
    # A database that lived through v43 carries the projection table; seed a row
    # to prove the drop is unconditional (the pre-migration backup snapshot is
    # the recovery path for historical rows).
    conn.execute(
        "INSERT INTO self_update_runs ("
        "id, base_commit, candidate_commit, phase, status, created_at, updated_at"
        ") VALUES ('run-1', 'aaa', 'bbb', 'completed', 'succeeded', 't0', 't0')"
    )
    conn.commit()

    assert 57 in run_migrations(conn, str(db_path))
    tables = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "self_update_runs" not in tables
    assert run_migrations(conn, str(db_path)) == []
    assert current_version(conn) >= 57


def test_v45_adds_task_projection_outbox_and_lifecycle_history(
    tmp_path: Path,
):
    db_path = tmp_path / "schema-43.db"
    conn = connect(db_path)
    init_db(conn)
    through_v45 = [migration for migration in MIGRATIONS if migration[0] <= 45]
    run_migrations(conn, str(db_path), migrations=through_v45)
    conn.execute("DROP TABLE task_projection_outbox")
    conn.execute(
        "CREATE UNIQUE INDEX uq_master_projections_source_type "
        "ON master_projections("
        "owner_user_id, source_table, source_id, projection_type)"
    )
    conn.execute("DELETE FROM schema_migrations WHERE version = 45")

    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v45,
    ) == [45]
    assert (
        run_migrations(
            conn,
            str(db_path),
            migrations=through_v45,
        )
        == []
    )
    assert current_version(conn) == 45
    assert {
        row[1] for row in conn.execute("PRAGMA table_info(task_projection_outbox)")
    } == {
        "id",
        "job_id",
        "task_event_id",
        "projection_epoch",
        "task_status",
        "mutation",
        "state",
        "projection_id",
        "failure_code",
        "attempt_count",
        "created_at",
        "updated_at",
    }
    projection_indexes = {
        row[1] for row in conn.execute("PRAGMA index_list(master_projections)")
    }
    assert "uq_master_projections_source_type" not in projection_indexes


def _v46_recovery_database(
    tmp_path: Path,
    name: str,
) -> tuple[sqlite3.Connection, Path, dict[str, int]]:
    db_path = tmp_path / name
    conn = connect(db_path)
    init_db(conn)
    through_v45 = [migration for migration in MIGRATIONS if migration[0] <= 45]
    run_migrations(conn, str(db_path), migrations=through_v45)
    conn.execute("DROP TABLE task_recovery_outbox")
    conn.execute("DROP TABLE task_projection_outbox")
    conn.execute("DELETE FROM schema_migrations WHERE version = 45")
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v45,
    ) == [45]

    through_v46 = [migration for migration in MIGRATIONS if migration[0] <= 46]
    assert run_migrations(conn, str(db_path), migrations=through_v46) == [46]
    owner_id = conn.execute(
        "INSERT INTO users(username, os_user) VALUES ('audit-owner', 'owner')"
    ).lastrowid
    master_session_id = conn.execute(
        "INSERT INTO sessions(title, owner_user_id, mode) "
        "VALUES ('Master', ?, 'master')",
        (owner_id,),
    ).lastrowid
    task_session_id = conn.execute(
        "INSERT INTO sessions(title, owner_user_id) VALUES ('Task', ?)",
        (owner_id,),
    ).lastrowid
    job_id = conn.execute(
        "INSERT INTO jobs(session_id, title, status, created_by, "
        "origin_master_session_id) VALUES (?, 'Recovery', 'queued', ?, ?)",
        (task_session_id, owner_id, master_session_id),
    ).lastrowid
    return (
        conn,
        db_path,
        {
            "master_session_id": int(master_session_id),
            "task_session_id": int(task_session_id),
            "job_id": int(job_id),
        },
    )


def _recovery_task_event(
    conn: sqlite3.Connection,
    *,
    task_session_id: int,
    seq: int,
) -> int:
    return int(
        conn.execute(
            "INSERT INTO events(session_id, seq, type, payload) "
            "VALUES (?, ?, 'job.update', '{}')",
            (task_session_id, seq),
        ).lastrowid
    )


def _recovery_payload(job_id: int, checkpoint_id: int) -> str:
    return json.dumps(
        {
            "job_id": job_id,
            "checkpoint_id": checkpoint_id,
            "actor": {"id": 1, "username": "audit-owner"},
            "prior_status": "failed",
            "restored_status": "queued",
            "discarded_progress": [],
            "conflicting_progress": [],
        }
    )


def _projected_v46_recovery(
    conn: sqlite3.Connection,
    *,
    job_id: int,
    task_event_id: int,
    master_session_id: int,
    recovery_json: str,
) -> int:
    message_id = int(
        conn.execute(
            "INSERT INTO messages(session_id, role, content, author) "
            "VALUES (?, 'assistant', 'Recovered Task.', 'Master')",
            (master_session_id,),
        ).lastrowid
    )
    event_seq = int(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE session_id = ?",
            (master_session_id,),
        ).fetchone()[0]
    )
    event_id = int(
        conn.execute(
            "INSERT INTO events(session_id, seq, type, payload) "
            "VALUES (?, ?, 'master.task.recovered', '{}')",
            (master_session_id, event_seq),
        ).lastrowid
    )
    return int(
        conn.execute(
            "INSERT INTO task_recovery_outbox("
            "job_id, task_event_id, projection_revision, recovery_json, "
            "state, master_session_id, message_id, event_id"
            ") VALUES (?, ?, 2, ?, 'projected', ?, ?, ?)",
            (
                job_id,
                task_event_id,
                recovery_json,
                master_session_id,
                message_id,
                event_id,
            ),
        ).lastrowid
    )


def _v48_correction_database(
    tmp_path: Path,
    name: str,
    *,
    pair_count: int = 2,
) -> tuple[sqlite3.Connection, Path, dict[str, int], list[int]]:
    conn, db_path, ids = _v46_recovery_database(tmp_path, name)
    for index in range(pair_count):
        predecessor_event_id = _recovery_task_event(
            conn,
            task_session_id=ids["task_session_id"],
            seq=index * 2 + 1,
        )
        successor_event_id = _recovery_task_event(
            conn,
            task_session_id=ids["task_session_id"],
            seq=index * 2 + 2,
        )
        conn.execute(
            "INSERT INTO task_recovery_outbox("
            "job_id, task_event_id, projection_revision, recovery_json, "
            "state, master_session_id, superseded_by_event_id"
            ") VALUES (?, ?, ?, ?, 'superseded', ?, ?)",
            (
                ids["job_id"],
                predecessor_event_id,
                index + 1,
                _recovery_payload(ids["job_id"], index + 1),
                ids["master_session_id"],
                successor_event_id,
            ),
        )
        _projected_v46_recovery(
            conn,
            job_id=ids["job_id"],
            task_event_id=successor_event_id,
            master_session_id=ids["master_session_id"],
            recovery_json=_recovery_payload(
                ids["job_id"],
                pair_count + index + 1,
            ),
        )
    through_v48 = [migration for migration in MIGRATIONS if migration[0] <= 48]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v48,
    ) == [47, 48]
    correction_ids = [
        int(row["id"])
        for row in conn.execute(
            "SELECT id FROM task_recovery_corrections ORDER BY first_task_event_id"
        ).fetchall()
    ]
    return conn, db_path, ids, correction_ids


def _deliver_v47_correction(
    conn: sqlite3.Connection,
    *,
    correction_id: int,
    label: str,
) -> tuple[int, int]:
    correction = conn.execute(
        "SELECT correction.*, successor.task_event_id "
        "AS successor_task_event_id "
        "FROM task_recovery_corrections AS correction "
        "JOIN task_recovery_outbox AS successor "
        "ON successor.id = correction.successor_outbox_id "
        "WHERE correction.id = ?",
        (correction_id,),
    ).fetchone()
    message_id = int(
        conn.execute(
            "INSERT INTO messages(session_id, role, content, author) "
            "VALUES (?, 'assistant', ?, 'Master')",
            (
                correction["master_session_id"],
                f"Legacy correction {label}",
            ),
        ).lastrowid
    )
    event_seq = int(
        conn.execute(
            "SELECT COALESCE(MAX(seq), 0) + 1 FROM events WHERE session_id = ?",
            (correction["master_session_id"],),
        ).fetchone()[0]
    )
    event_id = int(
        conn.execute(
            "INSERT INTO events(session_id, seq, type, payload) "
            "VALUES (?, ?, "
            "'master.task.recovery_history_corrected', ?)",
            (
                correction["master_session_id"],
                event_seq,
                json.dumps(
                    {
                        "message_id": message_id,
                        "task_id": correction["job_id"],
                        "gap_count": correction["gap_count"],
                        "first_task_event_id": correction["first_task_event_id"],
                        "last_task_event_id": correction["last_task_event_id"],
                        "successor_task_event_id": correction[
                            "successor_task_event_id"
                        ],
                    }
                ),
            ),
        ).lastrowid
    )
    conn.execute(
        "UPDATE task_recovery_corrections "
        "SET state = 'projected', message_id = ?, event_id = ?, "
        "failure_code = NULL, attempt_count = attempt_count + 1 "
        "WHERE id = ?",
        (message_id, event_id, correction_id),
    )
    return message_id, event_id


def test_v48_retains_published_successor_ordering_gap(tmp_path: Path):
    conn, db_path, ids = _v46_recovery_database(
        tmp_path,
        "schema-46-published-successor.db",
    )
    first_event_id = _recovery_task_event(
        conn,
        task_session_id=ids["task_session_id"],
        seq=1,
    )
    successor_event_id = _recovery_task_event(
        conn,
        task_session_id=ids["task_session_id"],
        seq=2,
    )
    first_payload = _recovery_payload(ids["job_id"], 1)
    first_outbox_id = int(
        conn.execute(
            "INSERT INTO task_recovery_outbox("
            "job_id, task_event_id, projection_revision, recovery_json, "
            "state, master_session_id, superseded_by_event_id, "
            "failure_code, attempt_count, created_at, updated_at"
            ") VALUES (?, ?, 1, ?, 'superseded', ?, ?, "
            "'projection_failed', 3, "
            "'2026-07-20 01:02:03', '2026-07-20 04:05:06')",
            (
                ids["job_id"],
                first_event_id,
                first_payload,
                ids["master_session_id"],
                successor_event_id,
            ),
        ).lastrowid
    )
    successor_outbox_id = _projected_v46_recovery(
        conn,
        job_id=ids["job_id"],
        task_event_id=successor_event_id,
        master_session_id=ids["master_session_id"],
        recovery_json=_recovery_payload(ids["job_id"], 2),
    )

    assert run_migrations(conn, str(db_path)) == [
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert run_migrations(conn, str(db_path)) == []
    assert current_version(conn) == 67
    gap = dict(
        conn.execute(
            "SELECT id, task_event_id, recovery_json, state, "
            "ordering_successor_id, failure_code, attempt_count, created_at "
            "FROM task_recovery_outbox WHERE id = ?",
            (first_outbox_id,),
        ).fetchone()
    )
    assert gap == {
        "id": first_outbox_id,
        "task_event_id": first_event_id,
        "recovery_json": first_payload,
        "state": "legacy_ordering_gap",
        "ordering_successor_id": successor_outbox_id,
        "failure_code": None,
        "attempt_count": 3,
        "created_at": "2026-07-20 01:02:03",
    }
    assert dict(
        conn.execute(
            "SELECT job_id, successor_outbox_id, gap_count, "
            "first_task_event_id, last_task_event_id, "
            "first_successor_task_event_id, "
            "last_successor_task_event_id, state "
            "FROM task_recovery_corrections"
        ).fetchone()
    ) == {
        "job_id": ids["job_id"],
        "successor_outbox_id": successor_outbox_id,
        "gap_count": 1,
        "first_task_event_id": first_event_id,
        "last_task_event_id": first_event_id,
        "first_successor_task_event_id": successor_event_id,
        "last_successor_task_event_id": successor_event_id,
        "state": "pending",
    }
    assert dict(
        conn.execute(
            "SELECT job_id, predecessor_outbox_id, successor_outbox_id, "
            "kind, predecessor_task_event_id, successor_task_event_id, "
            "predecessor_publication_event_id, "
            "successor_publication_event_id "
            "FROM task_recovery_ordering_gaps"
        ).fetchone()
    ) == {
        "job_id": ids["job_id"],
        "predecessor_outbox_id": first_outbox_id,
        "successor_outbox_id": successor_outbox_id,
        "kind": "unpublished_predecessor",
        "predecessor_task_event_id": first_event_id,
        "successor_task_event_id": successor_event_id,
        "predecessor_publication_event_id": None,
        "successor_publication_event_id": conn.execute(
            "SELECT event_id FROM task_recovery_outbox WHERE id = ?",
            (successor_outbox_id,),
        ).fetchone()["event_id"],
    }
    with pytest.raises(
        sqlite3.IntegrityError,
        match="legacy recovery ordering gap is immutable",
    ):
        conn.execute(
            "UPDATE task_recovery_outbox SET recovery_json = '{}' WHERE id = ?",
            (first_outbox_id,),
        )
    conn.execute("DELETE FROM jobs WHERE id = ?", (ids["job_id"],))
    assert conn.execute("SELECT COUNT(*) FROM task_recovery_outbox").fetchone()[0] == 0
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 0
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_ordering_gaps").fetchone()[0]
        == 0
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_history_tombstones"
        ).fetchone()[0]
        == 1
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_correction_history"
        ).fetchone()[0]
        == 1
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_ordering_gap_history"
        ).fetchone()[0]
        == 1
    )


def test_v48_keeps_unpublished_recoveries_strictly_orderable(
    tmp_path: Path,
):
    conn, db_path, ids = _v46_recovery_database(
        tmp_path,
        "schema-46-unpublished-recoveries.db",
    )
    event_ids = [
        _recovery_task_event(
            conn,
            task_session_id=ids["task_session_id"],
            seq=seq,
        )
        for seq in range(1, 5)
    ]
    for index in (0, 2):
        conn.execute(
            "INSERT INTO task_recovery_outbox("
            "job_id, task_event_id, projection_revision, recovery_json, "
            "state, master_session_id, superseded_by_event_id, failure_code"
            ") VALUES (?, ?, ?, ?, 'superseded', ?, ?, ?)",
            (
                ids["job_id"],
                event_ids[index],
                index + 1,
                _recovery_payload(ids["job_id"], index + 1),
                ids["master_session_id"],
                event_ids[index + 1],
                ("focus_attribution_unavailable" if index == 0 else None),
            ),
        )
        conn.execute(
            "INSERT INTO task_recovery_outbox("
            "job_id, task_event_id, projection_revision, recovery_json, "
            "state, master_session_id"
            ") VALUES (?, ?, ?, ?, 'pending', ?)",
            (
                ids["job_id"],
                event_ids[index + 1],
                index + 2,
                _recovery_payload(ids["job_id"], index + 2),
                ids["master_session_id"],
            ),
        )

    assert run_migrations(conn, str(db_path)) == [
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT task_event_id, state, ordering_successor_id "
            "FROM task_recovery_outbox ORDER BY task_event_id"
        ).fetchall()
    ] == [
        (event_ids[0], "failed_attribution", None),
        (event_ids[1], "pending", None),
        (event_ids[2], "pending", None),
        (event_ids[3], "pending", None),
    ]
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 0
    )


def test_v48_migration_is_atomic_and_idempotent(tmp_path: Path):
    conn, db_path, ids = _v46_recovery_database(
        tmp_path,
        "schema-46-interrupted-ordering-gap.db",
    )
    first_event_id = _recovery_task_event(
        conn,
        task_session_id=ids["task_session_id"],
        seq=1,
    )
    successor_event_id = _recovery_task_event(
        conn,
        task_session_id=ids["task_session_id"],
        seq=2,
    )
    conn.execute(
        "INSERT INTO task_recovery_outbox("
        "job_id, task_event_id, projection_revision, recovery_json, "
        "state, master_session_id, superseded_by_event_id"
        ") VALUES (?, ?, 1, ?, 'superseded', ?, ?)",
        (
            ids["job_id"],
            first_event_id,
            _recovery_payload(ids["job_id"], 1),
            ids["master_session_id"],
            successor_event_id,
        ),
    )
    _projected_v46_recovery(
        conn,
        job_id=ids["job_id"],
        task_event_id=successor_event_id,
        master_session_id=ids["master_session_id"],
        recovery_json=_recovery_payload(ids["job_id"], 2),
    )
    through_v47 = [migration for migration in MIGRATIONS if migration[0] <= 47]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v47,
    ) == [47]
    migration48 = next(entry[2] for entry in MIGRATIONS if entry[0] == 48)

    conn.execute("BEGIN")
    migration48(conn)
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 1
    )
    conn.execute("ROLLBACK")
    assert "ordering_successor_id" not in {
        row[1]
        for row in conn.execute("PRAGMA table_info(task_recovery_outbox)").fetchall()
    }

    conn.execute("BEGIN")
    migration48(conn)
    conn.execute("COMMIT")
    conn.execute("BEGIN")
    migration48(conn)
    conn.execute("COMMIT")
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 1
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_outbox "
            "WHERE state = 'legacy_ordering_gap'"
        ).fetchone()[0]
        == 1
    )


def test_v50_schema_separates_markers_and_recovery_coverage(
    tmp_path: Path,
):
    conn, db_path, _ = _v46_recovery_database(
        tmp_path,
        "schema-46-final-contract.db",
    )

    assert run_migrations(conn, str(db_path)) == [
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert run_migrations(conn, str(db_path)) == []
    assert current_version(conn) == 67
    assert {
        row[1] for row in conn.execute("PRAGMA table_info(task_recovery_outbox)")
    } == {
        "id",
        "job_id",
        "task_event_id",
        "recovery_json",
        "state",
        "master_session_id",
        "message_id",
        "event_id",
        "ordering_successor_id",
        "failure_code",
        "attempt_count",
        "created_at",
        "updated_at",
    }
    assert {
        row[1] for row in conn.execute("PRAGMA table_info(task_recovery_corrections)")
    } >= {
        "job_id",
        "marker_kind",
        "successor_outbox_id",
        "gap_count",
        "first_task_event_id",
        "last_task_event_id",
        "first_successor_task_event_id",
        "last_successor_task_event_id",
        "state",
        "message_id",
        "event_id",
    }
    defaults = {
        row[1]: row[4]
        for row in conn.execute("PRAGMA table_info(task_recovery_corrections)")
    }
    assert defaults["first_successor_task_event_id"] == "1"
    assert defaults["last_successor_task_event_id"] == "1"
    assert {
        row[1] for row in conn.execute("PRAGMA table_info(task_recovery_ordering_gaps)")
    } >= {
        "job_id",
        "predecessor_outbox_id",
        "successor_outbox_id",
        "kind",
        "predecessor_task_event_id",
        "successor_task_event_id",
        "predecessor_publication_event_id",
        "successor_publication_event_id",
    }
    assert {
        row[1]
        for row in conn.execute("PRAGMA table_info(task_recovery_correction_gaps)")
    } >= {"correction_id", "gap_id", "created_at"}
    assert {
        row[1]
        for row in conn.execute("PRAGMA index_list(task_recovery_corrections)")
        if row[2]
    } == {"uq_task_recovery_corrections_active_job"}
    assert {row[1] for row in conn.execute("PRAGMA table_info(jobs)")} >= {
        "projection_revision",
        "projection_state",
    }
    assert {
        row["name"]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' "
            "AND name LIKE '%projection_revision%'"
        ).fetchall()
    } == set()


def test_v49_detects_reversals_and_aggregates_corrections_per_task(
    tmp_path: Path,
):
    conn, db_path, ids = _v46_recovery_database(
        tmp_path,
        "schema-46-projected-reversals.db",
    )
    owner_id = int(
        conn.execute(
            "SELECT owner_user_id FROM sessions WHERE id = ?",
            (ids["master_session_id"],),
        ).fetchone()[0]
    )
    second_session_id = int(
        conn.execute(
            "INSERT INTO sessions(title, owner_user_id) VALUES ('Second Task', ?)",
            (owner_id,),
        ).lastrowid
    )
    second_job_id = int(
        conn.execute(
            "INSERT INTO jobs(session_id, title, status, created_by, "
            "origin_master_session_id) "
            "VALUES (?, 'Ordered recovery', 'queued', ?, ?)",
            (
                second_session_id,
                owner_id,
                ids["master_session_id"],
            ),
        ).lastrowid
    )
    first_events = [
        _recovery_task_event(
            conn,
            task_session_id=ids["task_session_id"],
            seq=1,
        ),
        _recovery_task_event(
            conn,
            task_session_id=ids["task_session_id"],
            seq=2,
        ),
        _recovery_task_event(
            conn,
            task_session_id=ids["task_session_id"],
            seq=3,
        ),
        _recovery_task_event(
            conn,
            task_session_id=ids["task_session_id"],
            seq=4,
        ),
    ]
    second_events = [
        _recovery_task_event(
            conn,
            task_session_id=second_session_id,
            seq=1,
        ),
        _recovery_task_event(
            conn,
            task_session_id=second_session_id,
            seq=2,
        ),
    ]
    for index in (1, 0, 3, 2):
        _projected_v46_recovery(
            conn,
            job_id=ids["job_id"],
            task_event_id=first_events[index],
            master_session_id=ids["master_session_id"],
            recovery_json=_recovery_payload(ids["job_id"], index + 1),
        )
    for index in (0, 1):
        _projected_v46_recovery(
            conn,
            job_id=second_job_id,
            task_event_id=second_events[index],
            master_session_id=ids["master_session_id"],
            recovery_json=_recovery_payload(second_job_id, index + 1),
        )
    preserved = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, job_id, task_event_id, recovery_json, state, "
            "master_session_id, message_id, event_id, attempt_count, "
            "created_at, updated_at "
            "FROM task_recovery_outbox ORDER BY id"
        ).fetchall()
    ]

    assert run_migrations(conn, str(db_path)) == [
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert run_migrations(conn, str(db_path)) == []
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT predecessor_task_event_id, successor_task_event_id, "
            "kind FROM task_recovery_ordering_gaps "
            "WHERE job_id = ? ORDER BY predecessor_task_event_id",
            (ids["job_id"],),
        ).fetchall()
    ] == [
        (first_events[0], first_events[1], "projected_reversal"),
        (first_events[2], first_events[3], "projected_reversal"),
    ]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_ordering_gaps WHERE job_id = ?",
            (second_job_id,),
        ).fetchone()[0]
        == 0
    )
    assert dict(
        conn.execute(
            "SELECT job_id, marker_kind, gap_count, first_task_event_id, "
            "last_task_event_id, first_successor_task_event_id, "
            "last_successor_task_event_id, state "
            "FROM task_recovery_corrections"
        ).fetchone()
    ) == {
        "job_id": ids["job_id"],
        "marker_kind": "aggregate",
        "gap_count": 2,
        "first_task_event_id": first_events[0],
        "last_task_event_id": first_events[2],
        "first_successor_task_event_id": first_events[1],
        "last_successor_task_event_id": first_events[3],
        "state": "pending",
    }
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 1
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_correction_gaps").fetchone()[0]
        == 2
    )
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT id, job_id, task_event_id, recovery_json, state, "
            "master_session_id, message_id, event_id, attempt_count, "
            "created_at, updated_at "
            "FROM task_recovery_outbox ORDER BY id"
        ).fetchall()
    ] == preserved
    with pytest.raises(
        sqlite3.IntegrityError,
        match="legacy recovery ordering gap record is immutable",
    ):
        conn.execute(
            "UPDATE task_recovery_ordering_gaps SET kind = 'unpublished_predecessor'"
        )


def test_v49_migration_is_atomic_and_idempotent(tmp_path: Path):
    conn, db_path, ids = _v46_recovery_database(
        tmp_path,
        "schema-46-reversal-interrupted.db",
    )
    predecessor_event_id = _recovery_task_event(
        conn,
        task_session_id=ids["task_session_id"],
        seq=1,
    )
    successor_event_id = _recovery_task_event(
        conn,
        task_session_id=ids["task_session_id"],
        seq=2,
    )
    _projected_v46_recovery(
        conn,
        job_id=ids["job_id"],
        task_event_id=successor_event_id,
        master_session_id=ids["master_session_id"],
        recovery_json=_recovery_payload(ids["job_id"], 2),
    )
    _projected_v46_recovery(
        conn,
        job_id=ids["job_id"],
        task_event_id=predecessor_event_id,
        master_session_id=ids["master_session_id"],
        recovery_json=_recovery_payload(ids["job_id"], 1),
    )
    through_v48 = [migration for migration in MIGRATIONS if migration[0] <= 48]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v48,
    ) == [47, 48]
    migration49 = next(entry[2] for entry in MIGRATIONS if entry[0] == 49)

    conn.execute("BEGIN")
    migration49(conn)
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_ordering_gaps").fetchone()[0]
        == 1
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 1
    )
    conn.execute("ROLLBACK")
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_ordering_gaps").fetchone()[0]
        == 0
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 0
    )

    conn.execute("BEGIN")
    migration49(conn)
    conn.execute("COMMIT")
    conn.execute("BEGIN")
    migration49(conn)
    conn.execute("COMMIT")
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_ordering_gaps").fetchone()[0]
        == 1
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 1
    )


def test_v50_preserves_multiple_delivered_v47_markers_before_v48(
    tmp_path: Path,
):
    conn, db_path, _, correction_ids = _v48_correction_database(
        tmp_path,
        "schema-48-delivered-corrections.db",
    )
    for index, correction_id in enumerate(correction_ids, start=1):
        _deliver_v47_correction(
            conn,
            correction_id=correction_id,
            label=str(index),
        )
    before_corrections = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, job_id, successor_outbox_id, gap_count, "
            "first_task_event_id, last_task_event_id, state, "
            "master_session_id, message_id, event_id, failure_code, "
            "attempt_count, created_at, updated_at "
            "FROM task_recovery_corrections ORDER BY id"
        ).fetchall()
    ]
    before_history = [
        tuple(row)
        for row in conn.execute(
            "SELECT event.id, event.payload, message.id, message.content "
            "FROM events AS event "
            "JOIN messages AS message "
            "ON message.id = json_extract(event.payload, '$.message_id') "
            "WHERE event.type = "
            "'master.task.recovery_history_corrected' "
            "ORDER BY event.id"
        ).fetchall()
    ]
    conn.commit()

    init_db(conn)
    assert run_migrations(conn, str(db_path)) == [49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67]
    assert run_migrations(conn, str(db_path)) == []
    after_corrections = [
        tuple(row)
        for row in conn.execute(
            "SELECT id, job_id, successor_outbox_id, gap_count, "
            "first_task_event_id, last_task_event_id, state, "
            "master_session_id, message_id, event_id, failure_code, "
            "attempt_count, created_at, updated_at "
            "FROM task_recovery_corrections ORDER BY id"
        ).fetchall()
    ]
    assert after_corrections == before_corrections
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT marker_kind, state FROM task_recovery_corrections ORDER BY id"
        ).fetchall()
    ] == [
        ("legacy_partial", "projected"),
        ("legacy_partial", "projected"),
    ]
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_correction_gaps").fetchone()[0]
        == 2
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_corrections WHERE state != 'projected'"
        ).fetchone()[0]
        == 0
    )
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT event.id, event.payload, message.id, message.content "
            "FROM events AS event "
            "JOIN messages AS message "
            "ON message.id = json_extract(event.payload, '$.message_id') "
            "WHERE event.type = "
            "'master.task.recovery_history_corrected' "
            "ORDER BY event.id"
        ).fetchall()
    ] == before_history
    with pytest.raises(
        sqlite3.IntegrityError,
        match="delivered recovery correction is immutable",
    ):
        conn.execute(
            "UPDATE task_recovery_corrections SET gap_count = 9 WHERE id = ?",
            (correction_ids[0],),
        )


def test_v50_recovers_multiple_delivered_markers_from_v48_history(
    tmp_path: Path,
):
    conn, db_path, _, correction_ids = _v48_correction_database(
        tmp_path,
        "schema-49-delivered-corrections.db",
    )
    replacement_id = correction_ids[1] + 37
    conn.execute(
        "UPDATE task_recovery_corrections SET id = ? WHERE id = ?",
        (replacement_id, correction_ids[1]),
    )
    correction_ids[1] = replacement_id
    for index, correction_id in enumerate(correction_ids, start=1):
        _deliver_v47_correction(
            conn,
            correction_id=correction_id,
            label=str(index),
        )
    before_history = [
        tuple(row)
        for row in conn.execute(
            "SELECT event.id, event.payload, message.id, message.content "
            "FROM events AS event "
            "JOIN messages AS message "
            "ON message.id = json_extract(event.payload, '$.message_id') "
            "WHERE event.type = "
            "'master.task.recovery_history_corrected' "
            "ORDER BY event.id"
        ).fetchall()
    ]
    conn.commit()
    through_v49 = [migration for migration in MIGRATIONS if migration[0] <= 49]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v49,
    ) == [49]
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 1
    )
    assert [
        int(row["correction_id"])
        for row in conn.execute(
            "SELECT correction_id FROM "
            "task_recovery_delivered_marker_staging "
            "ORDER BY correction_id"
        ).fetchall()
    ] == sorted(correction_ids)

    assert run_migrations(conn, str(db_path)) == [50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67]
    assert [
        int(row["id"])
        for row in conn.execute(
            "SELECT id FROM task_recovery_corrections ORDER BY id"
        ).fetchall()
    ] == sorted(correction_ids)
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT marker_kind, state, gap_count "
            "FROM task_recovery_corrections ORDER BY event_id"
        ).fetchall()
    ] == [
        ("legacy_partial", "projected", 1),
        ("legacy_partial", "projected", 1),
    ]
    assert (
        conn.execute(
            "SELECT COUNT(DISTINCT correction_id) FROM task_recovery_correction_gaps"
        ).fetchone()[0]
        == 2
    )
    assert (
        conn.execute(
            "SELECT COUNT(DISTINCT gap_id) FROM task_recovery_correction_gaps"
        ).fetchone()[0]
        == 2
    )
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT event.id, event.payload, message.id, message.content "
            "FROM events AS event "
            "JOIN messages AS message "
            "ON message.id = json_extract(event.payload, '$.message_id') "
            "WHERE event.type = "
            "'master.task.recovery_history_corrected' "
            "ORDER BY event.id"
        ).fetchall()
    ] == before_history


def test_v50_records_pre_staging_identity_loss_without_inventing_markers(
    tmp_path: Path,
):
    conn, db_path, _, correction_ids = _v48_correction_database(
        tmp_path,
        "schema-49-unstaged-delivered-corrections.db",
    )
    delivered_links = [
        _deliver_v47_correction(
            conn,
            correction_id=correction_id,
            label=str(index),
        )
        for index, correction_id in enumerate(correction_ids, start=1)
    ]
    through_v49 = [migration for migration in MIGRATIONS if migration[0] <= 49]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v49,
    ) == [49]
    conn.execute("DROP TRIGGER task_recovery_delivered_marker_staging_immutable")
    conn.execute("DROP TRIGGER task_recovery_delivered_marker_staging_delete_immutable")
    conn.execute("DROP TABLE task_recovery_delivered_marker_staging_gaps")
    conn.execute("DROP TABLE task_recovery_delivered_marker_staging")

    assert run_migrations(conn, str(db_path)) == [50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67]
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 0
    )
    losses = [
        dict(row)
        for row in conn.execute(
            "SELECT observed_correction_id, message_id, event_id, reason "
            "FROM task_recovery_legacy_losses ORDER BY event_id"
        ).fetchall()
    ]
    assert len(losses) == 2
    assert [row["reason"] for row in losses] == [
        "v48_identity_unavailable",
        "v48_identity_unavailable",
    ]
    assert [
        (int(row["message_id"]), int(row["event_id"])) for row in losses
    ] == delivered_links
    assert (
        conn.execute(
            "SELECT COUNT(DISTINCT gap_id) FROM task_recovery_legacy_loss_gaps"
        ).fetchone()[0]
        == 2
    )


@pytest.mark.parametrize("delete_kind", ["job", "task_session"])
def test_recovery_audit_identity_survives_task_source_deletion(
    tmp_path: Path,
    delete_kind: str,
):
    conn, db_path, ids, correction_ids = _v48_correction_database(
        tmp_path,
        f"recovery-history-{delete_kind}.db",
    )
    delivered_links = [
        _deliver_v47_correction(
            conn,
            correction_id=correction_id,
            label=str(index),
        )
        for index, correction_id in enumerate(correction_ids, start=1)
    ]
    init_db(conn)
    assert run_migrations(conn, str(db_path)) == [49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67]
    source_before = [
        (int(row["id"]), int(row["task_event_id"]))
        for row in conn.execute(
            "SELECT id, task_event_id FROM task_recovery_outbox "
            "WHERE job_id = ? ORDER BY id",
            (ids["job_id"],),
        ).fetchall()
    ]
    coverage_before = [
        tuple(row)
        for row in conn.execute(
            "SELECT correction_id, gap_id, created_at "
            "FROM task_recovery_correction_gaps "
            "ORDER BY correction_id, gap_id"
        ).fetchall()
    ]
    if delete_kind == "job":
        conn.execute("DELETE FROM jobs WHERE id = ?", (ids["job_id"],))
    else:
        conn.execute(
            "DELETE FROM sessions WHERE id = ?",
            (ids["task_session_id"],),
        )

    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 0
    )
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_ordering_gaps").fetchone()[0]
        == 0
    )
    assert [
        int(row["id"])
        for row in conn.execute(
            "SELECT id FROM task_recovery_correction_history ORDER BY id"
        ).fetchall()
    ] == sorted(correction_ids)
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT correction_id, gap_id, created_at "
            "FROM task_recovery_correction_gap_history "
            "ORDER BY correction_id, gap_id"
        ).fetchall()
    ] == coverage_before
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_ordering_gap_history"
        ).fetchone()[0]
        == 2
    )
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT message_id, event_id "
            "FROM task_recovery_correction_history ORDER BY event_id"
        ).fetchall()
    ] == delivered_links
    assert all(
        conn.execute(
            "SELECT 1 FROM messages WHERE id = ?",
            (message_id,),
        ).fetchone()
        and conn.execute(
            "SELECT 1 FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()
        for message_id, event_id in delivered_links
    )
    assert [
        int(row["correction_id"])
        for row in conn.execute(
            "SELECT correction_id FROM "
            "task_recovery_delivered_marker_staging "
            "ORDER BY correction_id"
        ).fetchall()
    ] == sorted(correction_ids)
    assert dict(
        conn.execute(
            "SELECT job_id, task_session_id, master_session_id, "
            "first_task_event_id, last_task_event_id, "
            "first_recovery_outbox_id, last_recovery_outbox_id, "
            "capture_source, deletion_source "
            "FROM task_recovery_history_tombstones WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()
    ) == {
        "job_id": ids["job_id"],
        "task_session_id": ids["task_session_id"],
        "master_session_id": ids["master_session_id"],
        "first_task_event_id": min(pair[1] for pair in source_before),
        "last_task_event_id": max(pair[1] for pair in source_before),
        "first_recovery_outbox_id": min(pair[0] for pair in source_before),
        "last_recovery_outbox_id": max(pair[0] for pair in source_before),
        "capture_source": ("job" if delete_kind == "job" else "session"),
        "deletion_source": ("job" if delete_kind == "job" else "task_event"),
    }
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT recovery_outbox_id, task_event_id, "
            "task_session_id, master_session_id "
            "FROM task_recovery_source_history "
            "WHERE job_id = ? ORDER BY recovery_outbox_id",
            (ids["job_id"],),
        ).fetchall()
    ] == [
        (
            outbox_id,
            task_event_id,
            ids["task_session_id"],
            ids["master_session_id"],
        )
        for outbox_id, task_event_id in source_before
    ]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(
        sqlite3.IntegrityError,
        match="archived recovery correction is immutable",
    ):
        conn.execute(
            "UPDATE task_recovery_correction_history "
            "SET gap_count = gap_count + 1 WHERE id = ?",
            (correction_ids[0],),
        )


def test_recovery_source_identity_survives_event_and_later_cascades(
    tmp_path: Path,
):
    conn, db_path, ids, _ = _v48_correction_database(
        tmp_path,
        "recovery-source-event-cascade.db",
    )
    init_db(conn)
    assert run_migrations(conn, str(db_path)) == [49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67]
    source_before = [
        (int(row["id"]), int(row["task_event_id"]))
        for row in conn.execute(
            "SELECT id, task_event_id FROM task_recovery_outbox "
            "WHERE job_id = ? ORDER BY id",
            (ids["job_id"],),
        ).fetchall()
    ]

    conn.execute(
        "DELETE FROM events WHERE id = ?",
        (source_before[0][1],),
    )
    conn.execute(
        "DELETE FROM events WHERE id = ?",
        (source_before[0][1],),
    )
    tombstone = dict(
        conn.execute(
            "SELECT * FROM task_recovery_history_tombstones WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()
    )
    source_history = [
        tuple(row)
        for row in conn.execute(
            "SELECT recovery_outbox_id, task_event_id, "
            "task_session_id, master_session_id "
            "FROM task_recovery_source_history "
            "WHERE job_id = ? ORDER BY recovery_outbox_id",
            (ids["job_id"],),
        ).fetchall()
    ]
    assert tombstone["task_session_id"] == ids["task_session_id"]
    assert tombstone["master_session_id"] == ids["master_session_id"]
    assert tombstone["capture_source"] == "event"
    assert tombstone["deletion_source"] == "task_event"
    assert source_history == [
        (
            outbox_id,
            task_event_id,
            ids["task_session_id"],
            ids["master_session_id"],
        )
        for outbox_id, task_event_id in source_before
    ]

    conn.execute(
        "DELETE FROM sessions WHERE id = ?",
        (ids["task_session_id"],),
    )
    conn.execute("DELETE FROM jobs WHERE id = ?", (ids["job_id"],))
    assert (
        dict(
            conn.execute(
                "SELECT * FROM task_recovery_history_tombstones WHERE job_id = ?",
                (ids["job_id"],),
            ).fetchone()
        )
        == tombstone
    )
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT recovery_outbox_id, task_event_id, "
            "task_session_id, master_session_id "
            "FROM task_recovery_source_history "
            "WHERE job_id = ? ORDER BY recovery_outbox_id",
            (ids["job_id"],),
        ).fetchall()
    ] == source_history
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v52_completes_partial_recovery_tombstone_atomically(
    tmp_path: Path,
):
    conn, db_path, ids, _ = _v48_correction_database(
        tmp_path,
        "recovery-source-partial-tombstone.db",
    )
    init_db(conn)
    through_v51 = [migration for migration in MIGRATIONS if migration[0] <= 51]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v51,
    ) == [49, 50, 51]
    source_before = [
        (int(row["id"]), int(row["task_event_id"]))
        for row in conn.execute(
            "SELECT id, task_event_id FROM task_recovery_outbox "
            "WHERE job_id = ? ORDER BY id",
            (ids["job_id"],),
        ).fetchall()
    ]
    conn.execute(
        "INSERT INTO task_recovery_history_tombstones("
        "job_id, task_session_id, master_session_id, deletion_source"
        ") VALUES (?, NULL, NULL, 'task_event')",
        (ids["job_id"],),
    )
    migration52 = next(entry[2] for entry in MIGRATIONS if entry[0] == 52)

    conn.execute("BEGIN")
    migration52(conn)
    assert (
        conn.execute(
            "SELECT task_session_id FROM task_recovery_history_tombstones "
            "WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()[0]
        == ids["task_session_id"]
    )
    conn.execute("ROLLBACK")
    assert (
        conn.execute(
            "SELECT task_session_id FROM task_recovery_history_tombstones "
            "WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()[0]
        is None
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_source_history WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()[0]
        == 0
    )

    assert run_migrations(conn, str(db_path)) == [52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67]
    assert run_migrations(conn, str(db_path)) == []
    tombstone = dict(
        conn.execute(
            "SELECT job_id, task_session_id, master_session_id, "
            "first_task_event_id, last_task_event_id, "
            "first_recovery_outbox_id, last_recovery_outbox_id, "
            "capture_source, deletion_source "
            "FROM task_recovery_history_tombstones WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()
    )
    assert tombstone == {
        "job_id": ids["job_id"],
        "task_session_id": ids["task_session_id"],
        "master_session_id": ids["master_session_id"],
        "first_task_event_id": min(pair[1] for pair in source_before),
        "last_task_event_id": max(pair[1] for pair in source_before),
        "first_recovery_outbox_id": min(pair[0] for pair in source_before),
        "last_recovery_outbox_id": max(pair[0] for pair in source_before),
        "capture_source": "outbox",
        "deletion_source": "task_event",
    }
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT recovery_outbox_id, task_event_id, "
            "task_session_id, master_session_id "
            "FROM task_recovery_source_history "
            "WHERE job_id = ? ORDER BY recovery_outbox_id",
            (ids["job_id"],),
        ).fetchall()
    ] == [
        (
            outbox_id,
            task_event_id,
            ids["task_session_id"],
            ids["master_session_id"],
        )
        for outbox_id, task_event_id in source_before
    ]
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_session_identity_losses "
            "WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()[0]
        == 0
    )
    with pytest.raises(
        sqlite3.IntegrityError,
        match="recovery history tombstone identity is immutable",
    ):
        conn.execute(
            "UPDATE task_recovery_history_tombstones "
            "SET task_session_id = task_session_id + 1 "
            "WHERE job_id = ?",
            (ids["job_id"],),
        )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v53_repairs_v51_node_session_guess_from_event_provenance(
    tmp_path: Path,
):
    conn, db_path, ids, _ = _v48_correction_database(
        tmp_path,
        "recovery-source-v51-node-guess.db",
    )
    init_db(conn)
    through_v52 = [migration for migration in MIGRATIONS if migration[0] <= 52]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v52,
    ) == [49, 50, 51, 52]
    owner_id = int(
        conn.execute(
            "SELECT owner_user_id FROM sessions WHERE id = ?",
            (ids["task_session_id"],),
        ).fetchone()[0]
    )
    node_session_id = int(
        conn.execute(
            "INSERT INTO sessions(title, owner_user_id, job_id) "
            "VALUES ('Graph node', ?, ?)",
            (owner_id, ids["job_id"]),
        ).lastrowid
    )
    conn.execute(
        "UPDATE jobs SET session_id = NULL WHERE id = ?",
        (ids["job_id"],),
    )
    conn.execute(
        "DELETE FROM sessions WHERE id = ?",
        (node_session_id,),
    )
    assert (
        conn.execute(
            "SELECT task_session_id FROM task_recovery_history_tombstones "
            "WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()[0]
        == node_session_id
    )

    assert run_migrations(conn, str(db_path)) == [53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67]
    assert run_migrations(conn, str(db_path)) == []
    assert (
        conn.execute(
            "SELECT task_session_id FROM task_recovery_history_tombstones "
            "WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()[0]
        == ids["task_session_id"]
    )
    assert dict(
        conn.execute(
            "SELECT job_id, reason, observed_task_session_id "
            "FROM task_recovery_session_identity_losses "
            "WHERE job_id = ?",
            (ids["job_id"],),
        ).fetchone()
    ) == {
        "job_id": ids["job_id"],
        "reason": "unverified_v51_session_discarded",
        "observed_task_session_id": node_session_id,
    }
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v53_never_promotes_mixed_graph_sessions_to_task_identity(
    tmp_path: Path,
):
    db_path = tmp_path / "recovery-source-v52-mixed-nodes.db"
    conn = connect(db_path)
    init_db(conn)
    through_v52 = [migration for migration in MIGRATIONS if migration[0] <= 52]
    run_migrations(conn, str(db_path), migrations=through_v52)
    owner_id = int(
        conn.execute(
            "INSERT INTO users(username, os_user) VALUES ('mixed-owner', 'mixed-owner')"
        ).lastrowid
    )
    job_id = int(
        conn.execute(
            "INSERT INTO jobs(title, status, created_by) "
            "VALUES ('Mixed graph recovery', 'queued', ?)",
            (owner_id,),
        ).lastrowid
    )
    node_session_ids = [
        int(
            conn.execute(
                "INSERT INTO sessions(title, owner_user_id, job_id) VALUES (?, ?, ?)",
                (f"Node {index}", owner_id, job_id),
            ).lastrowid
        )
        for index in (1, 2)
    ]
    source_ids: list[tuple[int, int, int]] = []
    for seq, session_id in enumerate(node_session_ids, start=1):
        task_event_id = int(
            conn.execute(
                "INSERT INTO events(session_id, seq, type, payload) "
                "VALUES (?, ?, 'job.update', '{}')",
                (session_id, seq),
            ).lastrowid
        )
        outbox_id = int(
            conn.execute(
                "INSERT INTO task_recovery_outbox("
                "job_id, task_event_id, recovery_json"
                ") VALUES (?, ?, '{}')",
                (job_id, task_event_id),
            ).lastrowid
        )
        source_ids.append((outbox_id, task_event_id, session_id))

    conn.execute(
        "DELETE FROM sessions WHERE id = ?",
        (node_session_ids[0],),
    )
    assert (
        conn.execute(
            "SELECT task_session_id FROM task_recovery_history_tombstones "
            "WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        == node_session_ids[0]
    )

    assert run_migrations(conn, str(db_path)) == [53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67]
    assert (
        conn.execute(
            "SELECT task_session_id FROM task_recovery_history_tombstones "
            "WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        is None
    )
    assert dict(
        conn.execute(
            "SELECT reason, observed_task_session_id "
            "FROM task_recovery_session_identity_losses "
            "WHERE job_id = ?",
            (job_id,),
        ).fetchone()
    ) == {
        "reason": "unverified_v51_session_discarded",
        "observed_task_session_id": node_session_ids[0],
    }
    assert [
        tuple(row)
        for row in conn.execute(
            "SELECT recovery_outbox_id, task_event_id, task_session_id "
            "FROM task_recovery_source_history "
            "WHERE job_id = ? ORDER BY recovery_outbox_id",
            (job_id,),
        ).fetchall()
    ] == source_ids

    conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    assert (
        conn.execute(
            "SELECT task_session_id FROM task_recovery_history_tombstones "
            "WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        is None
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_session_identity_losses "
            "WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        == 1
    )
    assert run_migrations(conn, str(db_path)) == []
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v51_recovery_history_detachment_is_atomic_and_idempotent(
    tmp_path: Path,
):
    conn, db_path, _, correction_ids = _v48_correction_database(
        tmp_path,
        "recovery-history-v50-atomic.db",
    )
    _deliver_v47_correction(
        conn,
        correction_id=correction_ids[0],
        label="atomic",
    )
    through_v50 = [migration for migration in MIGRATIONS if migration[0] <= 50]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v50,
    ) == [49, 50]
    conn.execute("DROP TRIGGER IF EXISTS jobs_archive_recovery_history")
    conn.execute("DROP TRIGGER IF EXISTS task_recovery_outbox_archive_history")
    conn.commit()
    migration51 = next(entry[2] for entry in MIGRATIONS if entry[0] == 51)

    conn.execute("BEGIN")
    migration51(conn)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' "
            "AND name IN ("
            "'jobs_archive_recovery_history', "
            "'task_recovery_outbox_archive_history'"
            ")"
        ).fetchone()[0]
        == 2
    )
    conn.execute("ROLLBACK")
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' "
            "AND name IN ("
            "'jobs_archive_recovery_history', "
            "'task_recovery_outbox_archive_history'"
            ")"
        ).fetchone()[0]
        == 0
    )

    for _ in range(2):
        conn.execute("BEGIN")
        migration51(conn)
        conn.execute("COMMIT")
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'trigger' "
            "AND name IN ("
            "'jobs_archive_recovery_history', "
            "'task_recovery_outbox_archive_history'"
            ")"
        ).fetchone()[0]
        == 2
    )


def test_v50_aggregates_only_uncovered_gaps_atomically(
    tmp_path: Path,
):
    conn, db_path, _, correction_ids = _v48_correction_database(
        tmp_path,
        "schema-48-delivered-plus-pending.db",
    )
    message_id, event_id = _deliver_v47_correction(
        conn,
        correction_id=correction_ids[1],
        label="delivered",
    )
    message_before = tuple(
        conn.execute(
            "SELECT content, author FROM messages WHERE id = ?",
            (message_id,),
        ).fetchone()
    )
    event_before = str(
        conn.execute(
            "SELECT payload FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()[0]
    )
    conn.commit()
    init_db(conn)
    through_v49 = [migration for migration in MIGRATIONS if migration[0] <= 49]
    assert run_migrations(
        conn,
        str(db_path),
        migrations=through_v49,
    ) == [49]
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 1
    )
    migration50 = next(entry[2] for entry in MIGRATIONS if entry[0] == 50)

    conn.execute("BEGIN")
    migration50(conn)
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 2
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM task_recovery_corrections "
            "WHERE marker_kind = 'aggregate' AND state = 'pending'"
        ).fetchone()[0]
        == 1
    )
    conn.execute("ROLLBACK")
    assert (
        conn.execute("SELECT COUNT(*) FROM task_recovery_corrections").fetchone()[0]
        == 1
    )
    assert "marker_kind = 'legacy_partial'" not in " ".join(
        str(
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'table' "
                "AND name = 'task_recovery_corrections'"
            ).fetchone()[0]
        )
        .lower()
        .split()
    )

    conn.execute("BEGIN")
    migration50(conn)
    conn.execute("COMMIT")
    conn.execute("BEGIN")
    migration50(conn)
    conn.execute("COMMIT")
    markers = [
        dict(row)
        for row in conn.execute(
            "SELECT id, marker_kind, state, gap_count, "
            "first_task_event_id, last_task_event_id "
            "FROM task_recovery_corrections ORDER BY id"
        ).fetchall()
    ]
    assert [marker["marker_kind"] for marker in markers] == [
        "legacy_partial",
        "aggregate",
    ]
    assert [marker["state"] for marker in markers] == [
        "projected",
        "pending",
    ]
    assert [marker["gap_count"] for marker in markers] == [1, 1]
    assert (
        conn.execute(
            "SELECT COUNT(DISTINCT gap_id) FROM task_recovery_correction_gaps"
        ).fetchone()[0]
        == 2
    )
    assert (
        tuple(
            conn.execute(
                "SELECT content, author FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
        )
        == message_before
    )
    assert (
        conn.execute(
            "SELECT payload FROM events WHERE id = ?",
            (event_id,),
        ).fetchone()[0]
        == event_before
    )


def test_v54_backfills_schedule_timezone_project_and_disables_missing_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("TZ", "Asia/Jakarta")
    db_path = tmp_path / "schema-53-schedules.db"
    conn = connect(db_path)
    conn.executescript(
        """
        CREATE TABLE schema_migrations(
          version INTEGER PRIMARY KEY,
          description TEXT,
          applied_at TEXT NOT NULL
        );
        CREATE TABLE workflows(
          id INTEGER PRIMARY KEY,
          project_id INTEGER,
          inputs TEXT,
          graph TEXT
        );
        CREATE TABLE schedules(
          id INTEGER PRIMARY KEY,
          workflow_id INTEGER,
          project_id INTEGER,
          input TEXT,
          enabled INTEGER,
          updated_at TEXT
        );
        INSERT INTO schema_migrations(version, description, applied_at)
        VALUES (53, 'schema 53', CURRENT_TIMESTAMP);
        INSERT INTO workflows(id, project_id, inputs, graph)
        VALUES (
          7,
          11,
          '[]',
          '{"nodes":[{"id":"trigger","type":"trigger","trigger_kind":"manual",'
          || '"name":"When I run it","output_kind":"json","inputs":['
          || '{"id":"topic","label":"Topic","kind":"text","required":true}]}],'
          || '"edges":[]}'
        );
        INSERT INTO schedules(
          id, workflow_id, project_id, input, enabled, updated_at
        ) VALUES (9, 7, 22, '{}', 1, CURRENT_TIMESTAMP);
        """
    )

    schedule_migration = next(
        migration for migration in MIGRATIONS if migration[0] == 54
    )
    assert run_migrations(conn, str(db_path), migrations=[schedule_migration]) == [54]
    row = conn.execute(
        "SELECT project_id, timezone, enabled FROM schedules WHERE id = 9"
    ).fetchone()

    assert dict(row) == {
        "project_id": 11,
        "timezone": "Asia/Jakarta",
        "enabled": 0,
    }


def test_v54_rewrites_legacy_last_run_minute_so_current_minute_cannot_double_fire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from datetime import datetime, timezone

    from fastapi.testclient import TestClient

    from proxima_api import main
    from proxima_api.main import create_app
    from proxima_api.migrations import _rewrite_legacy_last_run_minute
    from proxima_api.schedule_policy import minute_claim_key, schedule_local_time

    monkeypatch.setenv("TZ", "Asia/Jakarta")
    db_path = tmp_path / "schema-53-claim.db"
    conn = connect(db_path)
    tick = datetime(2026, 6, 22, 2, 0, tzinfo=timezone.utc)
    local_now = schedule_local_time(tick, "Asia/Jakarta")
    legacy_key = local_now.strftime("%Y-%m-%dT%H:%M")
    expected_key = minute_claim_key(local_now, "Asia/Jakarta")
    conn.executescript(
        """
        CREATE TABLE schema_migrations(
          version INTEGER PRIMARY KEY,
          description TEXT,
          applied_at TEXT NOT NULL
        );
        CREATE TABLE workflows(
          id INTEGER PRIMARY KEY,
          project_id INTEGER,
          inputs TEXT,
          graph TEXT
        );
        CREATE TABLE schedules(
          id INTEGER PRIMARY KEY,
          workflow_id INTEGER,
          project_id INTEGER,
          cron TEXT NOT NULL,
          input TEXT,
          overlap_policy TEXT NOT NULL DEFAULT 'skip',
          enabled INTEGER NOT NULL DEFAULT 1,
          last_run_minute TEXT,
          updated_at TEXT
        );
        INSERT INTO schema_migrations(version, description, applied_at)
        VALUES (53, 'schema 53', CURRENT_TIMESTAMP);
        INSERT INTO workflows(id, project_id, inputs, graph)
        VALUES (7, 11, '[]', '{"nodes":[],"edges":[]}');
        INSERT INTO schedules(
          id, workflow_id, project_id, cron, input, overlap_policy, enabled,
          last_run_minute, updated_at
        ) VALUES (
          9, 7, 11, '0 9 * * *', '{}', 'skip', 1,
          '"""
        + legacy_key
        + """', CURRENT_TIMESTAMP
        );
        """
    )

    schedule_migration = next(
        migration for migration in MIGRATIONS if migration[0] == 54
    )
    assert run_migrations(conn, str(db_path), migrations=[schedule_migration]) == [54]
    rewritten = conn.execute(
        "SELECT last_run_minute, timezone, enabled FROM schedules WHERE id = 9"
    ).fetchone()
    assert dict(rewritten) == {
        "last_run_minute": expected_key,
        "timezone": "Asia/Jakarta",
        "enabled": 1,
    }
    assert legacy_key != expected_key
    conn.close()

    app = create_app(
        {
            "database_path": str(tmp_path / "live-claim.db"),
            "workspace_root": str(tmp_path / "ws"),
            "projectctl_path": "/usr/bin/true",
            "seed_users": [{"username": "owner", "os_user": "owner"}],
            "start_worker": False,
        }
    )
    client = TestClient(app)
    token = client.post("/auth/auto").json()["token"]
    client.headers.update({"Authorization": f"Bearer {token}"})
    workflow_id = client.post(
        "/api/workflows",
        json={"name": "Nightly", "steps": [{"name": "A", "instruction": "a"}]},
    ).json()["id"]
    schedule = client.post(
        "/api/schedules",
        json={
            "workflow_id": workflow_id,
            "cron": "0 9 * * *",
            "timezone": "Asia/Jakarta",
            "enabled": True,
        },
    ).json()
    live = app.state.db
    live.execute(
        "UPDATE schedules SET last_run_minute = ? WHERE id = ?",
        (legacy_key, schedule["id"]),
    )
    live.commit()
    _rewrite_legacy_last_run_minute(
        live, "Asia/Jakarta", int(schedule["id"]), legacy_key
    )
    live.commit()
    assert (
        live.execute(
            "SELECT last_run_minute FROM schedules WHERE id = ?",
            (schedule["id"],),
        ).fetchone()["last_run_minute"]
        == expected_key
    )
    assert main._scheduler_tick(app, now=tick) == []
    assert client.get("/api/jobs").json()["items"] == []


def test_schema_31_to_35_is_idempotent_and_preserves_replay_contract(
    tmp_path: Path,
):
    db_path = tmp_path / "schema-31.db"
    conn = connect(db_path)
    init_db(conn)
    run_migrations(conn, str(db_path))
    conn.execute("DELETE FROM schema_migrations WHERE version >= 32")
    conn.execute("DROP TABLE master_tool_calls")
    conn.execute("DROP TABLE master_projections")
    conn.execute("DROP TABLE graph_states")
    conn.execute("DROP TRIGGER jobs_ops_done_knowledge_rebuild")
    conn.execute("DROP TABLE knowledge_rebuild_intents")

    assert run_migrations(conn, str(db_path)) == [
        32,
        33,
        34,
        35,
        36,
        37,
        38,
        39,
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert run_migrations(conn, str(db_path)) == []
    assert current_version(conn) == 67
    assert {row[1] for row in conn.execute("PRAGMA table_info(master_tool_calls)")} == {
        "id",
        "master_session_id",
        "turn_root_run_id",
        "envelope_hash",
        "tool_name",
        "status",
        "result_json",
        "created_at",
        "completed_at",
    }
    assert {
        row[1] for row in conn.execute("PRAGMA table_info(master_projections)")
    } >= {
        "owner_user_id",
        "master_session_id",
        "projection_key",
        "projection_type",
        "source_table",
        "source_id",
        "message_id",
        "event_id",
    }
    assert {
        row[1] for row in conn.execute("PRAGMA table_info(master_message_context)")
    } >= {
        "message_id",
        "focus_mode",
        "focus_container_id",
        "target_mode",
        "target_container_id",
        "target_area_id",
    }


def test_schema_32_drift_fails_and_rolls_back_version_record(tmp_path: Path):
    db_path = tmp_path / "drifted-schema-31.db"
    conn = connect(db_path)
    init_db(conn)
    run_migrations(conn, str(db_path))
    conn.execute("DELETE FROM schema_migrations WHERE version >= 32")
    conn.execute("DROP TABLE master_tool_calls")
    conn.execute(
        "CREATE TABLE master_tool_calls("
        "id INTEGER PRIMARY KEY, master_session_id INTEGER NOT NULL)"
    )

    with pytest.raises(
        MasterPersistenceError,
        match="ledger schema is incomplete",
    ):
        run_migrations(conn, str(db_path))

    assert current_version(conn) == 31
    assert {row[1] for row in conn.execute("PRAGMA table_info(master_tool_calls)")} == {
        "id",
        "master_session_id",
    }


def test_schema_33_rejects_incomplete_projection_state(tmp_path: Path):
    db_path = tmp_path / "incomplete-projection.db"
    conn = connect(db_path)
    init_db(conn)
    run_migrations(conn, str(db_path))
    owner_id = conn.execute(
        "INSERT INTO users(username, os_user) VALUES ('projection-owner', 'owner')"
    ).lastrowid
    profile_id = conn.execute(
        "INSERT INTO profiles(user_id, slug, name, hermes_home, system_kind) "
        "VALUES (?, 'master', 'Master', '/tmp/master', 'master')",
        (owner_id,),
    ).lastrowid
    session_id = conn.execute(
        "INSERT INTO sessions(title, owner_user_id, profile_id, mode) "
        "VALUES ('Master', ?, ?, 'master')",
        (owner_id, profile_id),
    ).lastrowid
    conn.execute(
        "INSERT INTO master_projections("
        "owner_user_id, master_session_id, projection_key, projection_type, "
        "source_table, source_id, payload_json"
        ") VALUES (?, ?, 'partial', 'master.attention.required', "
        "'attention_items', 999, 'not-json')",
        (owner_id, session_id),
    )
    conn.execute("DELETE FROM schema_migrations WHERE version >= 33")

    with pytest.raises(RuntimeError, match="projection ledger"):
        run_migrations(conn, str(db_path))

    assert current_version(conn) == 32


def test_applies_pending_once_then_idempotent(tmp_path: Path):
    db = tmp_path / "h.db"
    conn = connect(db)
    migs = [(1, "add foo", _add_foo)]
    assert run_migrations(conn, str(db), migrations=migs) == [1]
    assert current_version(conn) == 1
    # foo table now exists
    assert conn.execute("SELECT COUNT(*) FROM foo").fetchone()[0] == 0
    # second run does nothing (no re-apply)
    assert run_migrations(conn, str(db), migrations=migs) == []


def test_backup_created_and_existing_data_preserved(tmp_path: Path):
    db = tmp_path / "h.db"
    conn = connect(db)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT)")
    conn.execute("INSERT INTO users(username) VALUES ('alice')")

    migs = [(1, "add nickname", _add_users_nickname)]
    run_migrations(conn, str(db), migrations=migs)

    # a backup snapshot was written before migrating
    backups = list((tmp_path / "backups").glob("*.pre-migration-*.db"))
    assert len(backups) == 1
    # original row survived and the new column exists
    row = conn.execute("SELECT username, nickname FROM users").fetchone()
    assert row["username"] == "alice"
    assert row["nickname"] is None
    # the backup still has the pre-migration shape (no nickname column)
    bconn = connect(backups[0])
    bcols = {r[1] for r in bconn.execute("PRAGMA table_info(users)").fetchall()}
    assert "nickname" not in bcols
    assert bconn.execute("SELECT username FROM users").fetchone()["username"] == "alice"


def test_failed_migration_rolls_back_and_does_not_record(tmp_path: Path):
    db = tmp_path / "h.db"
    conn = connect(db)

    def _boom(c):
        c.execute("CREATE TABLE half (id INTEGER)")
        raise RuntimeError("kaboom")

    try:
        run_migrations(conn, str(db), migrations=[(1, "boom", _boom)])
        assert False, "should have raised"
    except RuntimeError:
        pass
    # version unchanged, partial table rolled back
    assert current_version(conn) == 0
    assert (
        conn.execute("SELECT name FROM sqlite_master WHERE name='half'").fetchone()
        is None
    )


def test_v4_adds_runs_kind(tmp_path: Path):
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(tmp_path / "m.db")
    conn.row_factory = _sqlite3.Row
    conn.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY)")  # pre-kind shape
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY)"
    )  # for earlier migrations
    conn.execute("CREATE TABLE profiles (id INTEGER PRIMARY KEY)")
    conn.execute(
        "CREATE TABLE sessions (id INTEGER PRIMARY KEY)"
    )  # later migrations ALTER sessions
    applied = run_migrations(conn, str(tmp_path / "m.db"))
    assert 4 in applied
    cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
    assert "kind" in cols
    conn.execute("INSERT INTO runs DEFAULT VALUES")
    assert conn.execute("SELECT kind FROM runs").fetchone()["kind"] == "chat"


def test_v5_relabels_private_projects(tmp_path: Path):
    conn = connect(tmp_path / "h.db")
    conn.executescript("""
      CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT, visibility TEXT);
      INSERT INTO projects(name, visibility) VALUES ('carol (private)', 'private');
      INSERT INTO projects(name, visibility) VALUES ('Team Roadmap', 'shared');
    """)
    # earlier migrations need these tables to exist
    conn.executescript(
        "CREATE TABLE messages(id INTEGER PRIMARY KEY); CREATE TABLE profiles(id INTEGER PRIMARY KEY); CREATE TABLE runs(id INTEGER PRIMARY KEY); CREATE TABLE sessions(id INTEGER PRIMARY KEY);"
    )
    applied = run_migrations(conn, str(tmp_path / "h.db"))
    assert 5 in applied
    names = {r[0] for r in conn.execute("SELECT name FROM projects").fetchall()}
    assert "carol (personal)" in names  # relabelled
    assert "Team Roadmap" in names  # untouched
    assert not any("(private)" in n for n in names)


def test_v8_adds_sessions_manual_title(tmp_path: Path):
    import sqlite3 as _sqlite3

    conn = _sqlite3.connect(tmp_path / "m.db")
    conn.row_factory = _sqlite3.Row
    conn.executescript("""
      CREATE TABLE messages(id INTEGER PRIMARY KEY);
      CREATE TABLE profiles(id INTEGER PRIMARY KEY);
      CREATE TABLE runs(id INTEGER PRIMARY KEY);
      CREATE TABLE sessions(id INTEGER PRIMARY KEY, title TEXT NOT NULL);
    """)
    applied = run_migrations(conn, str(tmp_path / "m.db"))
    assert 8 in applied
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "manual_title" in cols
    conn.execute("INSERT INTO sessions(title) VALUES ('s')")
    assert (
        conn.execute("SELECT manual_title FROM sessions").fetchone()["manual_title"]
        == 0
    )


def test_v10_drops_project_members(tmp_path: Path):
    conn = connect(tmp_path / "m.db")
    conn.executescript("""
      CREATE TABLE messages(id INTEGER PRIMARY KEY);
      CREATE TABLE profiles(id INTEGER PRIMARY KEY);
      CREATE TABLE runs(id INTEGER PRIMARY KEY);
      CREATE TABLE sessions(id INTEGER PRIMARY KEY);
      CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT, visibility TEXT);
      CREATE TABLE project_members(project_id INTEGER, user_id INTEGER, role TEXT);
    """)
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='project_members'"
    ).fetchone()
    applied = run_migrations(conn, str(tmp_path / "m.db"))
    assert 10 in applied
    assert (
        conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='project_members'"
        ).fetchone()
        is None
    )


def test_migration_14_drops_dead_sessions_acp_session_id(tmp_path):
    """The legacy sessions.acp_session_id column is dropped; agent_sessions is the
    authoritative ACP-session store."""
    from proxima_api.db import connect, init_db
    from proxima_api.migrations import run_migrations

    # Simulate an old install that still has the dead column.
    db_path = tmp_path / "old.db"
    conn = connect(db_path)
    init_db(conn, [])
    conn.execute("ALTER TABLE sessions ADD COLUMN acp_session_id TEXT")

    # No migrations are recorded yet after init_db, so this runs 1..14 fresh;
    # migration 14 drops the column we just simulated an old install having.
    run_migrations(conn, str(db_path))

    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()}
    assert "acp_session_id" not in cols
    # agent_sessions (the real store) is untouched.
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='agent_sessions'"
    ).fetchone()


def test_migration_62_drops_dead_users_role(tmp_path):
    """users.role carried the multi-user 'environment_admin'/'member' distinction.
    Single-user has exactly one principal, so no code branches on it; the column
    is dropped and the owner row survives untouched."""
    from proxima_api.db import connect, init_db
    from proxima_api.migrations import run_migrations

    # Simulate a pre-v62 install that still has the column and a seeded value.
    db_path = tmp_path / "old.db"
    conn = connect(db_path)
    init_db(conn, [])
    conn.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'member'")
    conn.execute(
        "INSERT INTO users(username, os_user, role, password_hash) "
        "VALUES ('owner', 'ownerhost', 'environment_admin', 'digest')"
    )

    applied = run_migrations(conn, str(db_path))
    assert 62 in applied

    cols = {r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()}
    assert "role" not in cols
    row = conn.execute("SELECT * FROM users WHERE username = 'owner'").fetchone()
    assert row["os_user"] == "ownerhost"
    assert row["password_hash"] == "digest"


def test_migration_62_is_idempotent_on_a_fresh_schema(tmp_path):
    """A fresh init_db already has no users.role, so the migration must be a
    no-op rather than an error (every new install runs it)."""
    from proxima_api.db import connect, init_db
    from proxima_api.migrations import run_migrations

    db_path = tmp_path / "fresh.db"
    conn = connect(db_path)
    init_db(conn, [])
    assert "role" not in {
        r[1] for r in conn.execute("PRAGMA table_info(users)").fetchall()
    }
    assert 62 in run_migrations(conn, str(db_path))


def test_migration_63_extends_attention_into_the_inbox_ledger(tmp_path):
    """attention_items becomes the one notification ledger (#158): existing rows
    keep their identity, gain a public item_key, and start out unread so nothing
    an owner has not acknowledged silently vanishes from the header."""
    from proxima_api.db import connect, init_db
    from proxima_api.migrations import run_migrations

    db_path = tmp_path / "ledger.db"
    conn = connect(db_path)
    init_db(conn, [])
    # A pre-Inbox install: the ledger columns do not exist yet.
    conn.execute("DROP TRIGGER IF EXISTS attention_items_item_key")
    conn.execute("DROP INDEX IF EXISTS uq_attention_item_key")
    conn.execute("DROP INDEX IF EXISTS idx_attention_unread")
    for column in ("item_key", "severity", "body", "detail_json", "requires_action", "read_at"):
        _drop_column(conn, "attention_items", column)
    conn.execute(
        "INSERT INTO attention_items(kind, title, target_json, inline_ok, status, "
        "source_key) VALUES ('master_budget', 'Master unattended work stopped', "
        "'{\"reason\": \"turn budget exhausted\"}', 0, 'open', 'master-budget:1:x')"
    )

    assert 63 in run_migrations(conn, str(db_path))

    row = conn.execute("SELECT * FROM attention_items").fetchone()
    assert row["item_key"] == f"attention:{row['id']}"
    assert row["read_at"] is None
    assert row["status"] == "open"
    assert row["requires_action"] == 1
    # The trigger stamps the id for producers that never learned about it.
    conn.execute(
        "INSERT INTO attention_items(kind, title, status) "
        "VALUES ('permission_job', 'Allow?', 'open')"
    )
    fresh = conn.execute(
        "SELECT * FROM attention_items WHERE kind = 'permission_job'"
    ).fetchone()
    assert fresh["item_key"] == f"attention:{fresh['id']}"


def test_migration_63_is_idempotent_on_a_fresh_schema(tmp_path):
    """A fresh init_db already carries the ledger columns, so the migration must
    be a no-op rather than an error (every new install runs it)."""
    from proxima_api.db import connect, init_db
    from proxima_api.migrations import run_migrations

    db_path = tmp_path / "fresh-ledger.db"
    conn = connect(db_path)
    init_db(conn, [])
    assert 63 in run_migrations(conn, str(db_path))
    assert run_migrations(conn, str(db_path)) == []


def _drop_column(conn, table: str, column: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column in cols:
        conn.execute(f"ALTER TABLE {table} DROP COLUMN {column}")


def test_migration_15_adds_messages_run_id_fk_preserving_data(tmp_path):
    """messages.run_id becomes a real FK (ON DELETE SET NULL) via table rebuild,
    without losing rows or the inbound message_reviews reference."""
    from proxima_api.db import connect, init_db
    from proxima_api.migrations import run_migrations

    db_path = tmp_path / "m.db"
    conn = connect(db_path)
    init_db(conn, [])
    conn.execute("INSERT INTO users(username, os_user) VALUES ('u','u')")
    uid = conn.execute("SELECT id FROM users").fetchone()["id"]
    conn.execute("INSERT INTO sessions(title, owner_user_id) VALUES ('s', ?)", (uid,))
    sid = conn.execute("SELECT id FROM sessions").fetchone()["id"]
    conn.execute(
        "INSERT INTO runs(session_id, user_id, prompt) VALUES (?,?,'p')", (sid, uid)
    )
    rid = conn.execute("SELECT id FROM runs").fetchone()["id"]
    conn.execute(
        "INSERT INTO messages(session_id, role, content, run_id) VALUES (?,'assistant','hi',?)",
        (sid, rid),
    )
    mid = conn.execute("SELECT id FROM messages").fetchone()["id"]
    conn.execute(
        "INSERT INTO message_reviews(source_message_id, session_id, mode) VALUES (?,?,'validate')",
        (mid, sid),
    )

    run_migrations(conn, str(db_path))

    # FK exists, no integrity violations, rows + inbound reference preserved.
    assert any(
        r[3] == "run_id" and r[6] == "SET NULL"
        for r in conn.execute("PRAGMA foreign_key_list(messages)").fetchall()
    )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert (
        conn.execute("SELECT 1 FROM messages WHERE id=?", (mid,)).fetchone() is not None
    )
    assert (
        conn.execute(
            "SELECT 1 FROM message_reviews WHERE source_message_id=?", (mid,)
        ).fetchone()
        is not None
    )
    # the FK behaves: deleting the run nulls the pointer instead of dangling it.
    conn.execute("DELETE FROM runs WHERE id=?", (rid,))
    assert (
        conn.execute("SELECT run_id FROM messages WHERE id=?", (mid,)).fetchone()[
            "run_id"
        ]
        is None
    )


def test_sessions_pointer_fks_enforced_after_migration(tmp_path):
    """After the full migration chain, sessions.job_id/workflow_id are real FKs
    (ON DELETE SET NULL), task_id + the tasks table are gone, and integrity holds."""
    from proxima_api.db import connect, init_db
    from proxima_api.migrations import run_migrations

    db_path = tmp_path / "m.db"
    conn = connect(db_path)
    init_db(conn, [])
    run_migrations(conn, str(db_path))

    fks = {
        (r[3], r[2])
        for r in conn.execute("PRAGMA foreign_key_list(sessions)").fetchall()
    }
    assert ("job_id", "jobs") in fks and ("workflow_id", "workflows") in fks
    assert "task_id" not in {
        r[1] for r in conn.execute("PRAGMA table_info(sessions)").fetchall()
    }
    assert (
        conn.execute("SELECT name FROM sqlite_master WHERE name='tasks'").fetchone()
        is None
    )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    # FK behaves: deleting a workflow nulls a session's pointer instead of dangling it.
    conn.execute("INSERT INTO users(username, os_user) VALUES ('u','u')")
    uid = conn.execute("SELECT id FROM users").fetchone()["id"]
    wid = conn.execute("INSERT INTO workflows(name) VALUES ('w')").lastrowid
    conn.execute(
        "INSERT INTO sessions(title, owner_user_id, workflow_id) VALUES ('s',?,?)",
        (uid, wid),
    )
    sid = conn.execute("SELECT id FROM sessions").fetchone()["id"]
    conn.execute("DELETE FROM workflows WHERE id=?", (wid,))
    assert (
        conn.execute("SELECT workflow_id FROM sessions WHERE id=?", (sid,)).fetchone()[
            "workflow_id"
        ]
        is None
    )


def test_v18_wraps_existing_projects_as_containers(tmp_path: Path):
    """Migration note (spec, binding): each existing flat project wraps in place —
    a root that is itself a repo registers as the sole code area '.', a repo-less
    project gets zero code areas, and every project gets its single ops area.
    No files are moved; a path missing on this machine is fine."""
    repo_root = tmp_path / "repoproj"
    (repo_root / ".git").mkdir(parents=True)
    flat_root = tmp_path / "flatproj"
    (flat_root / "artifacts").mkdir(parents=True)

    conn = connect(tmp_path / "m.db")
    conn.executescript("""
      CREATE TABLE messages(id INTEGER PRIMARY KEY);
      CREATE TABLE profiles(id INTEGER PRIMARY KEY);
      CREATE TABLE runs(id INTEGER PRIMARY KEY);
      CREATE TABLE sessions(id INTEGER PRIMARY KEY);
      CREATE TABLE projects(id INTEGER PRIMARY KEY, name TEXT, visibility TEXT, path TEXT);
    """)
    conn.execute(
        "INSERT INTO projects(name, visibility, path) VALUES ('r', 'private', ?)",
        (str(repo_root),),
    )
    conn.execute(
        "INSERT INTO projects(name, visibility, path) VALUES ('f', 'private', ?)",
        (str(flat_root),),
    )
    conn.execute(
        "INSERT INTO projects(name, visibility, path) VALUES ('gone', 'private', ?)",
        (str(tmp_path / "missing"),),
    )

    applied = run_migrations(conn, str(tmp_path / "m.db"))
    assert 18 in applied

    def areas(pid: int) -> set[tuple[str, str, str]]:
        return {
            (r["kind"], r["rel_path"], r["source"])
            for r in conn.execute(
                "SELECT kind, rel_path, source FROM project_areas WHERE project_id = ?",
                (pid,),
            ).fetchall()
        }

    assert areas(1) == {("ops", ".", "auto"), ("code", ".", "auto")}
    assert areas(2) == {("ops", ".", "auto")}  # zero code areas is valid
    assert areas(3) == {("ops", ".", "auto")}  # missing path: nothing breaks


def test_v18_full_chain_enforces_single_ops_area(tmp_path: Path):
    import sqlite3 as _sqlite3

    conn = connect(tmp_path / "m.db")
    from proxima_api.db import init_db

    init_db(conn, [])
    run_migrations(conn, str(tmp_path / "m.db"))
    conn.execute("INSERT INTO users(username, os_user) VALUES ('u','u')")
    uid = conn.execute("SELECT id FROM users").fetchone()["id"]
    pid = conn.execute(
        "INSERT INTO projects(slug, name, path, owner_user_id) VALUES ('p','P','/tmp/nope',?)",
        (uid,),
    ).lastrowid
    conn.execute(
        "INSERT INTO project_areas(project_id, kind, rel_path) VALUES (?, 'ops', '.')",
        (pid,),
    )
    try:
        conn.execute(
            "INSERT INTO project_areas(project_id, kind, rel_path) VALUES (?, 'ops', 'other')",
            (pid,),
        )
        assert False, "second ops area must violate the partial unique index"
    except _sqlite3.IntegrityError:
        pass
    # Areas die with their project (ON DELETE CASCADE).
    conn.execute("DELETE FROM projects WHERE id = ?", (pid,))
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM project_areas WHERE project_id = ?", (pid,)
        ).fetchone()[0]
        == 0
    )


def test_v19_adds_job_target_binding_and_worktrees(tmp_path: Path):
    """Slice 2 (T1): existing jobs gain a NULL target_area_id (today's
    behavior - no repo binding) and the job_worktrees lifecycle table appears;
    a repo job's worktree row dies with its job (ON DELETE CASCADE)."""
    conn = connect(tmp_path / "m.db")
    conn.executescript("""
      CREATE TABLE users(id INTEGER PRIMARY KEY);
      CREATE TABLE messages(id INTEGER PRIMARY KEY);
      CREATE TABLE profiles(id INTEGER PRIMARY KEY);
      CREATE TABLE runs(id INTEGER PRIMARY KEY);
      CREATE TABLE sessions(id INTEGER PRIMARY KEY);
      CREATE TABLE jobs(id INTEGER PRIMARY KEY, title TEXT, status TEXT);
      INSERT INTO jobs(title, status) VALUES ('pre-existing', 'done');
    """)

    applied = run_migrations(conn, str(tmp_path / "m.db"))
    assert 19 in applied

    cols = {r[1] for r in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    assert "target_area_id" in cols
    assert (
        conn.execute("SELECT target_area_id FROM jobs").fetchone()["target_area_id"]
        is None
    )

    job_id = conn.execute(
        "INSERT INTO jobs(title, status) VALUES ('repo job', 'running')"
    ).lastrowid
    conn.execute(
        "INSERT INTO job_worktrees(job_id, repo_path, worktree_path, branch, base_branch, base_commit) "
        "VALUES (?, '/tmp/repo', '/tmp/wt', 'proxima/job-2', 'main', 'abc')",
        (job_id,),
    )
    assert (
        conn.execute(
            "SELECT status FROM job_worktrees WHERE job_id = ?", (job_id,)
        ).fetchone()["status"]
        == "active"
    )
    conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    assert conn.execute("SELECT COUNT(*) FROM job_worktrees").fetchone()[0] == 0


def test_v27_moves_workflow_inputs_onto_trigger_node(tmp_path: Path):
    db_path = tmp_path / "m.db"
    conn = connect(db_path)
    init_db(conn, [])
    conn.execute("INSERT INTO users(username, os_user) VALUES ('owner', 'owner')")
    owner_id = conn.execute("SELECT id FROM users").fetchone()["id"]
    graph = {
        "nodes": [
            {
                "id": "work",
                "type": "task",
                "name": "Draft",
                "instruction": "Draft {{topic}}",
            }
        ],
        "edges": [],
    }
    declared_inputs = [
        {
            "id": "topic",
            "label": "Topic",
            "type": "text",
            "required": True,
        }
    ]
    workflow_id = conn.execute(
        "INSERT INTO workflows(name, graph, inputs, created_by) VALUES (?, ?, ?, ?)",
        (
            "Legacy graph workflow",
            json.dumps(graph),
            json.dumps(declared_inputs),
            owner_id,
        ),
    ).lastrowid

    applied = run_migrations(conn, str(db_path))

    assert 27 in applied
    stored = conn.execute(
        "SELECT graph, inputs FROM workflows WHERE id = ?", (workflow_id,)
    ).fetchone()
    migrated_graph = json.loads(stored["graph"])
    trigger = migrated_graph["nodes"][0]
    assert trigger["type"] == "trigger"
    assert trigger["trigger_kind"] == "manual"
    assert trigger["inputs"] == declared_inputs
    assert migrated_graph["edges"] == [{"from": trigger["id"], "to": "work"}]
    assert json.loads(stored["inputs"]) == declared_inputs


def test_v28_migrates_schema_27_alpha_data_without_rewriting_backbone_rows(
    tmp_path: Path,
):
    from proxima_api.container_registry import migrate_legacy_ops_containers

    db_path = tmp_path / "schema-27.db"
    conn = connect(db_path)
    init_db(conn, [])
    conn.execute("DROP TABLE container_ops_migrations")
    conn.execute("DROP TABLE container_registry")
    current_version(conn)
    conn.executemany(
        "INSERT INTO schema_migrations(version, description, applied_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        [(version, f"schema {version}") for version in range(1, 28)],
    )

    root = tmp_path / "alpha-container"
    (root / "wiki").mkdir(parents=True)
    (root / "wiki" / "alpha.md").write_bytes(b"alpha history bytes")
    owner_id = conn.execute(
        "INSERT INTO users(username, os_user) VALUES ('owner', 'owner')"
    ).lastrowid
    container_id = conn.execute(
        "INSERT INTO projects(slug, name, path, owner_user_id) "
        "VALUES ('alpha-container', 'Alpha Container', ?, ?)",
        (str(root), owner_id),
    ).lastrowid
    ops_area_id = conn.execute(
        "INSERT INTO project_areas(project_id, kind, rel_path, source) "
        "VALUES (?, 'ops', '.', 'auto')",
        (container_id,),
    ).lastrowid
    profile_id = conn.execute(
        "INSERT INTO profiles(user_id, slug, name, hermes_home, system_kind) "
        "VALUES (?, 'alpha', 'Alpha', '/tmp/alpha-home', 'alpha')",
        (owner_id,),
    ).lastrowid
    session_id = conn.execute(
        "INSERT INTO sessions(title, owner_user_id, profile_id, mode) "
        "VALUES ('Alpha', ?, ?, 'alpha')",
        (owner_id, profile_id),
    ).lastrowid
    conn.execute("DROP INDEX IF EXISTS idx_jobs_origin_master")
    conn.execute(
        "ALTER TABLE jobs RENAME COLUMN origin_master_session_id TO alpha_session_id"
    )
    conn.execute(
        "CREATE INDEX idx_jobs_alpha ON jobs(alpha_session_id, status, created_at)"
    )
    job_id = conn.execute(
        "INSERT INTO jobs(title, project_id, created_by, alpha_session_id, target_area_id) "
        "VALUES ('Alpha task', ?, ?, ?, ?)",
        (container_id, owner_id, session_id, ops_area_id),
    ).lastrowid
    conn.execute(
        "INSERT INTO attention_items(kind, title, source_key) "
        "VALUES ('alpha', 'Existing attention', 'alpha-existing')"
    )

    assert run_migrations(conn, str(db_path)) == [
        28,
        29,
        30,
        31,
        32,
        33,
        34,
        35,
        36,
        37,
        38,
        39,
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert current_version(conn) == 67
    assert (
        conn.execute(
            "SELECT path_identity FROM projects WHERE id = ?",
            (container_id,),
        )
        .fetchone()["path_identity"]
        .startswith(("posix:", "windows:"))
    )
    assert migrate_legacy_ops_containers(conn) == {
        "complete": 1,
        "attention": 0,
    }

    assert (
        conn.execute(
            "SELECT slug, path FROM projects WHERE id = ?", (container_id,)
        ).fetchone()["slug"]
        == "alpha-container"
    )
    assert (
        conn.execute(
            "SELECT origin_master_session_id, target_area_id FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()["origin_master_session_id"]
        == session_id
    )
    assert (
        conn.execute(
            "SELECT mode FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()["mode"]
        == "master"
    )
    assert (
        conn.execute(
            "SELECT status FROM attention_items WHERE source_key = 'alpha-existing'"
        ).fetchone()["status"]
        == "open"
    )
    # The settle sweep never moves files (prune C2): the legacy "." layout
    # stays active and byte-identical until the owner opts into migration.
    assert (
        conn.execute(
            "SELECT rel_path FROM project_areas WHERE id = ?", (ops_area_id,)
        ).fetchone()["rel_path"]
        == "."
    )
    assert (root / "wiki" / "alpha.md").read_bytes() == b"alpha history bytes"
    assert not (root / "ops").exists()
    # The explicit opt-in migration still completes the physical move.
    from proxima_api.container_registry import migrate_container_ops

    assert migrate_container_ops(conn, container_id) is True
    assert (root / "ops" / "wiki" / "alpha.md").read_bytes() == b"alpha history bytes"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_v29_and_v30_add_safe_task_dependency_contracts_to_schema_28(
    tmp_path: Path,
):
    db_path = tmp_path / "schema-28.db"
    conn = connect(db_path)
    init_db(conn, [])
    conn.execute("DROP TABLE task_dependencies")
    conn.execute("DROP TABLE task_delegations")
    conn.execute("ALTER TABLE jobs DROP COLUMN blocked_reason")
    current_version(conn)
    conn.executemany(
        "INSERT INTO schema_migrations(version, description, applied_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        [(version, f"schema {version}") for version in range(1, 29)],
    )

    assert run_migrations(conn, str(db_path)) == [
        29,
        30,
        31,
        32,
        33,
        34,
        35,
        36,
        37,
        38,
        39,
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert current_version(conn) == 67
    assert "blocked_reason" in {
        row[1] for row in conn.execute("PRAGMA table_info(jobs)")
    }
    assert {
        "task_delegations",
        "task_dependencies",
    }.issubset(
        {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    )
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' "
        "AND name = 'task_dependencies_no_cycle'"
    ).fetchone()
    prerequisite_fk = next(
        row
        for row in conn.execute("PRAGMA foreign_key_list(task_dependencies)").fetchall()
        if row[3] == "depends_on_task_id"
    )
    assert prerequisite_fk[6] == "RESTRICT"
    delegation_container_fk = next(
        row
        for row in conn.execute("PRAGMA foreign_key_list(task_delegations)").fetchall()
        if row[3] == "container_id"
    )
    assert delegation_container_fk[6] == "RESTRICT"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def _prepare_schema_34_graph_fixture(tmp_path: Path):
    db_path = tmp_path / "schema-34.db"
    conn = connect(db_path)
    init_db(conn, [])
    conn.execute("DROP TABLE graph_states")
    current_version(conn)
    conn.executemany(
        "INSERT INTO schema_migrations(version, description, applied_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        [(version, f"schema {version}") for version in range(1, 35)],
    )
    return db_path, conn


def test_v35_graph_states_upgrade_rerun_and_scope_constraints(tmp_path: Path):
    db_path, conn = _prepare_schema_34_graph_fixture(tmp_path)
    apply_graph_states = next(m[2] for m in MIGRATIONS if m[0] == 35)

    assert run_migrations(
        conn,
        str(db_path),
        migrations=[m for m in MIGRATIONS if m[0] == 35],
    ) == [35]
    assert (
        run_migrations(
            conn,
            str(db_path),
            migrations=[m for m in MIGRATIONS if m[0] == 35],
        )
        == []
    )
    assert current_version(conn) == 35

    columns = {row[1] for row in conn.execute("PRAGMA table_info(graph_states)")}
    assert columns == {
        "id",
        "container_id",
        "area_id",
        "kind",
        "root_path",
        "graph_path",
        "source_fingerprint",
        "graph_sha256",
        "tool_version",
        "semantic_backend",
        "state",
        "generation",
        "last_success_at",
        "last_attempt_at",
        "last_error",
        "created_at",
        "updated_at",
    }
    indexes = {
        row[1]: bool(row[2]) for row in conn.execute("PRAGMA index_list(graph_states)")
    }
    assert indexes["uq_graph_states_knowledge"]
    assert indexes["uq_graph_states_code"]
    assert not indexes["idx_graph_states_container"]

    owner_id = conn.execute(
        "INSERT INTO users(username, os_user) VALUES ('graph-owner', 'owner')"
    ).lastrowid
    first_container = conn.execute(
        "INSERT INTO projects(slug, name, path, owner_user_id) "
        "VALUES ('first-graph', 'First', '/tmp/first-graph', ?)",
        (owner_id,),
    ).lastrowid
    second_container = conn.execute(
        "INSERT INTO projects(slug, name, path, owner_user_id) "
        "VALUES ('second-graph', 'Second', '/tmp/second-graph', ?)",
        (owner_id,),
    ).lastrowid
    wrong_area = conn.execute(
        "INSERT INTO project_areas(project_id, kind, rel_path, source) "
        "VALUES (?, 'code', '.', 'manual')",
        (second_container,),
    ).lastrowid

    with pytest.raises(
        sqlite3.IntegrityError,
        match="graph state Area is not an active code Area",
    ):
        conn.execute(
            "INSERT INTO graph_states("
            "container_id, area_id, kind, root_path, graph_path"
            ") VALUES (?, ?, 'code', '/tmp', '/tmp/graph.json')",
            (first_container, wrong_area),
        )
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    # Keep apply_graph_states referenced so static analysis sees the binding.
    assert callable(apply_graph_states)


def test_v35_graph_states_migration_rolls_back_as_one_transaction(
    tmp_path: Path,
):
    db_path, conn = _prepare_schema_34_graph_fixture(tmp_path)
    apply_graph_states = next(m[2] for m in MIGRATIONS if m[0] == 35)

    def apply_then_fail(connection):
        apply_graph_states(connection)
        raise RuntimeError("forced graph migration rollback")

    with pytest.raises(RuntimeError, match="forced graph migration rollback"):
        run_migrations(
            conn,
            str(db_path),
            migrations=[
                (
                    35,
                    "forced graph migration rollback",
                    apply_then_fail,
                )
            ],
        )

    assert current_version(conn) == 34
    assert (
        conn.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name = 'graph_states'"
        ).fetchone()
        is None
    )


def test_fresh_install_graph_states_matches_idempotent_migration(
    tmp_path: Path,
):
    db_path = tmp_path / "fresh.db"
    conn = connect(db_path)
    init_db(conn, [])
    apply_graph_states = next(m[2] for m in MIGRATIONS if m[0] == 35)
    apply_lifecycle = next(m[2] for m in MIGRATIONS if m[0] == 36)
    apply_knowledge_outbox = next(m[2] for m in MIGRATIONS if m[0] == 37)

    before = [
        tuple(row) for row in conn.execute("PRAGMA table_info(graph_states)").fetchall()
    ]
    apply_graph_states(conn)
    apply_lifecycle(conn)
    apply_knowledge_outbox(conn)
    after = [
        tuple(row) for row in conn.execute("PRAGMA table_info(graph_states)").fetchall()
    ]

    assert before == after
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' "
        "AND name = 'graph_states_area_scope_insert'"
    ).fetchone()
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def _prepare_schema_35_graph_fixture(tmp_path: Path):
    db_path = tmp_path / "schema-35.db"
    conn = connect(db_path)
    init_db(conn, [])
    # Drop lifecycle columns so migration 36 has work to do.
    conn.execute("DROP TABLE graph_states")
    conn.execute("DROP TRIGGER jobs_ops_done_knowledge_rebuild")
    conn.execute("DROP TABLE knowledge_rebuild_intents")
    next(m[2] for m in MIGRATIONS if m[0] == 35)(conn)
    current_version(conn)
    conn.executemany(
        "INSERT INTO schema_migrations(version, description, applied_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        [(version, f"schema {version}") for version in range(1, 36)],
    )
    return db_path, conn


def test_v36_and_v37_graph_lifecycle_upgrade_and_idempotent(tmp_path: Path):
    db_path, conn = _prepare_schema_35_graph_fixture(tmp_path)

    assert run_migrations(conn, str(db_path)) == [
        36,
        37,
        38,
        39,
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert run_migrations(conn, str(db_path)) == []
    assert current_version(conn) == 67

    columns = {row[1] for row in conn.execute("PRAGMA table_info(graph_states)")}
    assert {
        "repo_head",
        "pending_base_commit",
        "pending_head_commit",
        "rebuild_reason",
    }.issubset(columns)
    assert {
        row[1] for row in conn.execute("PRAGMA table_info(knowledge_rebuild_intents)")
    } == {
        "container_id",
        "reason",
        "intent_version",
        "created_at",
        "updated_at",
    }
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' "
        "AND name = 'jobs_ops_done_knowledge_rebuild'"
    ).fetchone()


def test_v39_preserves_epoch_identity_and_recovers_pending_fleet(
    tmp_path: Path,
):
    db_path = tmp_path / "schema-38-focus.db"
    conn = connect(db_path)
    conn.executescript(
        """
        CREATE TABLE projects(id INTEGER PRIMARY KEY);
        CREATE TABLE sessions(
          id INTEGER PRIMARY KEY,
          mode TEXT NOT NULL
        );
        CREATE TABLE master_focus_epochs(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          master_session_id INTEGER NOT NULL
            REFERENCES sessions(id) ON DELETE CASCADE,
          container_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE RESTRICT,
          started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          ended_at TEXT,
          version INTEGER NOT NULL
        );
        CREATE TABLE master_focus_state(
          master_session_id INTEGER PRIMARY KEY
            REFERENCES sessions(id) ON DELETE CASCADE,
          current_epoch_id INTEGER
            REFERENCES master_focus_epochs(id) ON DELETE SET NULL,
          pending_container_id INTEGER
            REFERENCES projects(id) ON DELETE SET NULL,
          version INTEGER NOT NULL DEFAULT 0,
          updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE runs(
          id INTEGER PRIMARY KEY,
          session_id INTEGER NOT NULL,
          focus_epoch_id INTEGER
        );
        CREATE TABLE messages(
          id INTEGER PRIMARY KEY,
          session_id INTEGER NOT NULL,
          run_id INTEGER
        );
        CREATE TABLE message_focus(
          message_id INTEGER PRIMARY KEY,
          focus_epoch_id INTEGER,
          focus_container_id INTEGER,
          subject_container_id INTEGER
        );
        INSERT INTO projects(id) VALUES (7);
        INSERT INTO sessions(id, mode) VALUES (3, 'master');
        INSERT INTO master_focus_epochs(
          id, master_session_id, container_id, version
        ) VALUES (11, 3, 7, 1);
        INSERT INTO master_focus_state(
          master_session_id, current_epoch_id, pending_container_id, version
        ) VALUES (3, 11, NULL, 2);
        INSERT INTO runs(id, session_id, focus_epoch_id)
        VALUES (13, 3, 11);
        INSERT INTO messages(id, session_id, run_id)
        VALUES (17, 3, 13);
        """
    )
    current_version(conn)
    conn.executemany(
        "INSERT INTO schema_migrations(version, description, applied_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        [(version, f"schema {version}") for version in range(1, 39)],
    )

    assert run_migrations(conn, str(db_path)) == [
        39,
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    assert current_version(conn) == 67
    state = conn.execute(
        "SELECT pending_focus, pending_container_id "
        "FROM master_focus_state WHERE master_session_id = 3"
    ).fetchone()
    assert dict(state) == {
        "pending_focus": 1,
        "pending_container_id": None,
    }
    assert all(
        row[3] != "container_id"
        for row in conn.execute(
            "PRAGMA foreign_key_list(master_focus_epochs)"
        ).fetchall()
    )
    attribution = conn.execute(
        "SELECT focus_epoch_id, focus_container_id "
        "FROM message_focus WHERE message_id = 17"
    ).fetchone()
    assert dict(attribution) == {
        "focus_epoch_id": 11,
        "focus_container_id": 7,
    }
    with pytest.raises(
        sqlite3.IntegrityError,
        match="Message Focus epoch attribution is immutable",
    ):
        conn.execute(
            "UPDATE message_focus SET focus_epoch_id = NULL WHERE message_id = 17"
        )
    with pytest.raises(
        sqlite3.IntegrityError,
        match="Run Focus epoch attribution is immutable",
    ):
        conn.execute("UPDATE runs SET focus_epoch_id = NULL WHERE id = 13")
    conn.execute("DELETE FROM projects WHERE id = 7")
    assert (
        conn.execute(
            "SELECT container_id FROM master_focus_epochs WHERE id = 11"
        ).fetchone()["container_id"]
        == 7
    )


def test_v40_persists_task_focus_after_origin_message_deletion(
    tmp_path: Path,
):
    db_path = tmp_path / "schema-39-task-focus.db"
    conn = connect(db_path)
    conn.executescript(
        """
        CREATE TABLE sessions(
          id INTEGER PRIMARY KEY,
          mode TEXT NOT NULL
        );
        CREATE TABLE master_focus_epochs(
          id INTEGER PRIMARY KEY,
          master_session_id INTEGER NOT NULL
            REFERENCES sessions(id) ON DELETE CASCADE,
          container_id INTEGER NOT NULL
        );
        CREATE TABLE messages(
          id INTEGER PRIMARY KEY,
          session_id INTEGER NOT NULL
            REFERENCES sessions(id) ON DELETE CASCADE
        );
        CREATE TABLE message_focus(
          message_id INTEGER PRIMARY KEY
            REFERENCES messages(id) ON DELETE CASCADE,
          focus_epoch_id INTEGER
        );
        CREATE TABLE task_delegations(
          id INTEGER PRIMARY KEY,
          origin_session_id INTEGER
            REFERENCES sessions(id) ON DELETE SET NULL,
          origin_message_id INTEGER
            REFERENCES messages(id) ON DELETE SET NULL
        );
        INSERT INTO sessions(id, mode) VALUES (3, 'master');
        INSERT INTO master_focus_epochs(
          id, master_session_id, container_id
        ) VALUES (11, 3, 7);
        INSERT INTO messages(id, session_id) VALUES (17, 3);
        INSERT INTO message_focus(message_id, focus_epoch_id)
        VALUES (17, 11);
        INSERT INTO task_delegations(
          id, origin_session_id, origin_message_id
        ) VALUES (19, 3, 17);
        """
    )
    current_version(conn)
    conn.executemany(
        "INSERT INTO schema_migrations(version, description, applied_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        [(version, f"schema {version}") for version in range(1, 40)],
    )

    assert run_migrations(conn, str(db_path)) == [
        40,
        41,
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    captured = conn.execute(
        "SELECT origin_focus_epoch_id, origin_focus_captured "
        "FROM task_delegations WHERE id = 19"
    ).fetchone()
    assert dict(captured) == {
        "origin_focus_epoch_id": 11,
        "origin_focus_captured": 1,
    }

    conn.execute("DELETE FROM messages WHERE id = 17")
    durable = conn.execute(
        "SELECT origin_message_id, origin_focus_epoch_id, "
        "origin_focus_captured FROM task_delegations WHERE id = 19"
    ).fetchone()
    assert dict(durable) == {
        "origin_message_id": None,
        "origin_focus_epoch_id": 11,
        "origin_focus_captured": 1,
    }
    with pytest.raises(
        sqlite3.IntegrityError,
        match="Focus attribution is immutable",
    ):
        conn.execute(
            "UPDATE task_delegations SET origin_focus_epoch_id = NULL WHERE id = 19"
        )


def test_v42_preserves_historical_master_scope_after_container_deletion(
    tmp_path: Path,
):
    db_path = tmp_path / "schema-41-master-scope.db"
    conn = connect(db_path)
    conn.executescript(
        """
        CREATE TABLE projects(id INTEGER PRIMARY KEY);
        CREATE TABLE project_areas(
          id INTEGER PRIMARY KEY,
          project_id INTEGER NOT NULL
            REFERENCES projects(id) ON DELETE CASCADE
        );
        CREATE TABLE sessions(id INTEGER PRIMARY KEY);
        CREATE TABLE messages(
          id INTEGER PRIMARY KEY,
          session_id INTEGER NOT NULL
            REFERENCES sessions(id) ON DELETE CASCADE
        );
        CREATE TABLE master_focus_epochs(
          id INTEGER PRIMARY KEY,
          master_session_id INTEGER NOT NULL
            REFERENCES sessions(id) ON DELETE CASCADE,
          container_id INTEGER NOT NULL
        );
        CREATE TABLE master_message_context(
          message_id INTEGER PRIMARY KEY
            REFERENCES messages(id) ON DELETE CASCADE,
          focus_mode TEXT NOT NULL,
          focus_container_id INTEGER
            REFERENCES projects(id) ON DELETE SET NULL,
          target_mode TEXT NOT NULL,
          target_container_id INTEGER
            REFERENCES projects(id) ON DELETE SET NULL,
          target_area_id INTEGER
            REFERENCES project_areas(id) ON DELETE SET NULL,
          created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE message_focus(
          message_id INTEGER PRIMARY KEY
            REFERENCES messages(id) ON DELETE CASCADE,
          focus_epoch_id INTEGER
            REFERENCES master_focus_epochs(id) ON DELETE SET NULL,
          focus_container_id INTEGER
            REFERENCES projects(id) ON DELETE SET NULL,
          subject_container_id INTEGER
            REFERENCES projects(id) ON DELETE SET NULL
        );
        CREATE TABLE events(
          id INTEGER PRIMARY KEY,
          payload TEXT NOT NULL
        );
        CREATE TABLE master_projections(
          message_id INTEGER,
          event_id INTEGER,
          payload_json TEXT NOT NULL
        );
        CREATE TRIGGER message_focus_epoch_immutable
        BEFORE UPDATE OF focus_epoch_id ON message_focus
        WHEN NEW.focus_epoch_id IS NOT OLD.focus_epoch_id
        BEGIN
          SELECT RAISE(
            ABORT,
            'Message Focus epoch attribution is immutable'
          );
        END;
        INSERT INTO projects(id) VALUES (7);
        INSERT INTO project_areas(id, project_id) VALUES (8, 7);
        INSERT INTO sessions(id) VALUES (3);
        INSERT INTO messages(id, session_id) VALUES (17, 3);
        INSERT INTO master_focus_epochs(
          id, master_session_id, container_id
        ) VALUES (11, 3, 7);
        INSERT INTO master_message_context(
          message_id, focus_mode, focus_container_id, target_mode,
          target_container_id, target_area_id
        ) VALUES (17, 'container', 7, 'explicit', 7, 8);
        INSERT INTO message_focus(
          message_id, focus_epoch_id, focus_container_id,
          subject_container_id
        ) VALUES (17, 11, 7, 7);
        INSERT INTO events(id, payload)
        VALUES (23, '{"message_id":17,"container_id":7}');
        INSERT INTO master_projections(
          message_id, event_id, payload_json
        ) VALUES (
          17, 23, '{"message_id":17,"container_id":7}'
        );
        """
    )
    current_version(conn)
    conn.executemany(
        "INSERT INTO schema_migrations(version, description, applied_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP)",
        [(version, f"schema {version}") for version in range(1, 42)],
    )

    assert run_migrations(conn, str(db_path)) == [
        42,
        43,
        44,
        45,
        46,
        47,
        48,
        49,
        50,
        51,
        52,
        53,
        54,
        55,
        56,
        57,
        58,
        59,
        60,
        61,
        62,
        63,
        64,
        65,
        66,
        67,
    ]
    conn.execute("DELETE FROM projects WHERE id = 7")
    context = conn.execute(
        "SELECT focus_container_id, target_container_id, target_area_id "
        "FROM master_message_context WHERE message_id = 17"
    ).fetchone()
    assert dict(context) == {
        "focus_container_id": 7,
        "target_container_id": 7,
        "target_area_id": 8,
    }
    attribution = conn.execute(
        "SELECT focus_epoch_id, focus_container_id, subject_container_id "
        "FROM message_focus WHERE message_id = 17"
    ).fetchone()
    assert dict(attribution) == {
        "focus_epoch_id": 11,
        "focus_container_id": 7,
        "subject_container_id": 7,
    }
    payload = json.loads(
        conn.execute("SELECT payload_json FROM master_projections").fetchone()[
            "payload_json"
        ]
    )
    assert payload["focus_epoch_id"] == 11
    assert payload["focus_container_id"] == 7
    assert payload["subject_container_id"] == 7
    assert (
        json.loads(conn.execute("SELECT payload FROM events").fetchone()["payload"])
        == payload
    )
    with pytest.raises(
        sqlite3.IntegrityError,
        match="Message Focus epoch attribution is immutable",
    ):
        conn.execute(
            "UPDATE message_focus SET focus_epoch_id = NULL WHERE message_id = 17"
        )


def test_master_decision_migration_skips_start_failure_and_keeps_owner(
    tmp_path: Path,
):
    db_path = tmp_path / "legacy-decisions.db"
    conn = connect(db_path)
    conn.executescript(SCHEMA)
    owner_id = conn.execute(
        "INSERT INTO users(username, os_user) VALUES ('owner', 'owner')"
    ).lastrowid
    session_id = conn.execute(
        "INSERT INTO sessions(title, mode, owner_user_id, project_id) "
        "VALUES ('Master', 'master', ?, NULL)",
        (owner_id,),
    ).lastrowid
    message_id = conn.execute(
        "INSERT INTO messages(session_id, role, content, author) "
        "VALUES (?, 'user', 'Choose a window', 'owner')",
        (session_id,),
    ).lastrowid
    job_id = conn.execute(
        "INSERT INTO jobs(title, status, engine, created_by, "
        "origin_master_session_id) VALUES ('Ship', 'queued', 'linear', ?, ?)",
        (owner_id, session_id),
    ).lastrowid
    owner_attention_id = conn.execute(
        "INSERT INTO attention_items("
        "kind, title, target_json, status, source_key"
        ") VALUES ("
        "'master_decision', 'Choose rollout window', ?, 'open', ?"
        ")",
        (
            json.dumps(
                {
                    "view": "master",
                    "message": "Should rollout happen Saturday or Sunday?",
                    "origin_message_id": message_id,
                    "job_id": job_id,
                    "origin_master_session_id": session_id,
                }
            ),
            f"master:{session_id}:rollout-window",
        ),
    ).lastrowid
    start_attention_id = conn.execute(
        "INSERT INTO attention_items("
        "kind, title, target_json, status, source_key"
        ") VALUES ("
        "'master_decision', 'Master could not start queued work', ?, 'open', ?"
        ")",
        (
            json.dumps(
                {
                    "view": "master",
                    "job_id": job_id,
                    "error": "runner missing",
                    "origin_master_session_id": session_id,
                }
            ),
            f"master-start:{job_id}",
        ),
    ).lastrowid
    # Simulate a pre-v55 database: ledger tables are absent, Attention remains.
    conn.execute("DROP TABLE IF EXISTS master_decisions")
    conn.execute("DROP TABLE IF EXISTS job_final_approval_intents")
    conn.commit()

    migration = next(item for item in MIGRATIONS if item[0] == 55)
    migration[2](conn)

    owner_row = conn.execute(
        "SELECT prompt, requesting_job_id, state FROM master_decisions "
        "WHERE attention_item_id = ?",
        (owner_attention_id,),
    ).fetchone()
    assert dict(owner_row) == {
        "prompt": "Should rollout happen Saturday or Sunday?",
        "requesting_job_id": job_id,
        "state": "pending",
    }
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM master_decisions WHERE attention_item_id = ?",
            (start_attention_id,),
        ).fetchone()[0]
        == 0
    )
    bare = conn.execute(
        "SELECT kind, status, target_json FROM attention_items WHERE id = ?",
        (start_attention_id,),
    ).fetchone()
    assert bare["kind"] == "master_decision"
    assert bare["status"] == "open"
    assert "decision_id" not in json.loads(bare["target_json"])
    assert conn.execute(
        "SELECT 1 FROM sqlite_master "
        "WHERE type = 'table' AND name = 'job_final_approval_intents'"
    ).fetchone()

    # Idempotent re-apply: owner decision stays singular, start-failure stays bare.
    migration[2](conn)
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM master_decisions WHERE attention_item_id = ?",
            (start_attention_id,),
        ).fetchone()[0]
        == 0
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM master_decisions WHERE attention_item_id = ?",
            (owner_attention_id,),
        ).fetchone()[0]
        == 1
    )


def test_v56_versions_turn_journal_root_semantics(tmp_path: Path):
    db_path = tmp_path / "turn-root.db"
    conn = connect(db_path)
    init_db(conn, [], None, None)
    applied = run_migrations(conn, str(db_path))
    assert applied == [] or 56 in applied or current_version(conn) >= 56
    # Fresh SCHEMA already carries the column; the migration must stay idempotent.
    assert "root_semantics" in {
        row[1] for row in conn.execute("PRAGMA table_info(turn_file_journals)")
    }
    assert run_migrations(conn, str(db_path)) == []
    assert current_version(conn) == 67


def _plant_pre_66_linear_rows(conn: sqlite3.Connection) -> dict[str, int]:
    """The pre-conversion fleet: linear templates and jobs in every state."""
    linear_workflow_id = conn.execute(
        "INSERT INTO workflows(name, steps, inputs) VALUES (?, ?, ?)",
        (
            "Linear recipe",
            json.dumps(
                [
                    {
                        "id": "research",
                        "name": "Research",
                        "instruction": "find {{topic}}",
                        "expected_output": "notes",
                        "review_required": True,
                    },
                    {"id": "draft", "name": "Draft", "instruction": "write it"},
                ]
            ),
            json.dumps(
                [{"id": "topic", "label": "Topic", "kind": "text", "required": True}]
            ),
        ),
    ).lastrowid
    empty_workflow_id = conn.execute(
        "INSERT INTO workflows(name) VALUES ('Empty recipe')"
    ).lastrowid
    queued_job_id = conn.execute(
        "INSERT INTO jobs(title, status, engine, steps_state) VALUES (?, 'queued', 'linear', ?)",
        (
            "Queued linear job",
            json.dumps(
                [
                    {"id": "s1", "name": "A", "instruction": "do a", "status": "queued"},
                    {"id": "s2", "name": "B", "instruction": "do b", "status": "queued"},
                ]
            ),
        ),
    ).lastrowid
    running_job_id = conn.execute(
        "INSERT INTO jobs(title, status, engine, steps_state) VALUES (?, 'running', 'linear', ?)",
        (
            "Running linear job",
            json.dumps(
                [{"id": "s1", "name": "A", "instruction": "do a", "status": "running"}]
            ),
        ),
    ).lastrowid
    review_job_id = conn.execute(
        "INSERT INTO jobs(title, status, engine, steps_state) VALUES (?, 'review', 'linear', ?)",
        (
            "Review linear job",
            json.dumps(
                [{"id": "s1", "name": "A", "instruction": "do a", "status": "done"}]
            ),
        ),
    ).lastrowid
    schedule_id = conn.execute(
        "INSERT INTO schedules(workflow_id, cron, enabled) VALUES (?, '0 9 * * *', 1)",
        (linear_workflow_id,),
    ).lastrowid
    return {
        "linear_workflow": int(linear_workflow_id),
        "empty_workflow": int(empty_workflow_id),
        "queued_job": int(queued_job_id),
        "running_job": int(running_job_id),
        "review_job": int(review_job_id),
        "schedule": int(schedule_id),
    }


def test_v66_converts_linear_templates_and_queued_jobs(tmp_path: Path):
    db_path = tmp_path / "linear-fleet.db"
    conn = connect(db_path)
    init_db(conn, [], None, None)
    run_migrations(conn, str(db_path))
    ids = _plant_pre_66_linear_rows(conn)
    schedule_before = tuple(
        conn.execute(
            "SELECT * FROM schedules WHERE id = ?", (ids["schedule"],)
        ).fetchone()
    )
    conn.execute("DELETE FROM schema_migrations WHERE version >= 66")
    conn.commit()

    assert run_migrations(conn, str(db_path)) == [66, 67]

    # The linear recipe becomes a graph template: trigger carries the intake
    # form, one agent node per step, chain edges, steps cleared.
    workflow = conn.execute(
        "SELECT graph, steps FROM workflows WHERE id = ?",
        (ids["linear_workflow"],),
    ).fetchone()
    assert workflow["steps"] == "[]"
    graph = json.loads(workflow["graph"])
    assert [node["id"] for node in graph["nodes"]] == ["trigger", "research", "draft"]
    trigger = graph["nodes"][0]
    assert trigger["type"] == "trigger"
    assert trigger["inputs"][0]["id"] == "topic"
    research = graph["nodes"][1]
    assert research["instruction"] == "find {{topic}}"
    assert research["expected_output"] == "notes"
    assert research["review_required"] is True
    assert research["output_kind"] == "text"
    assert graph["edges"] == [
        {"from": "trigger", "to": "research"},
        {"from": "research", "to": "draft"},
    ]

    # A recipe without steps was already a no-op and stays linear.
    assert (
        conn.execute(
            "SELECT graph FROM workflows WHERE id = ?", (ids["empty_workflow"],)
        ).fetchone()["graph"]
        is None
    )

    # The queued linear job freezes into a chain graph with pending node_states.
    job = conn.execute(
        "SELECT engine, graph, steps_state FROM jobs WHERE id = ?",
        (ids["queued_job"],),
    ).fetchone()
    assert job["engine"] == "graph"
    assert job["steps_state"] == "[]"
    job_graph = json.loads(job["graph"])
    assert [node["id"] for node in job_graph["nodes"]] == ["trigger", "s1", "s2"]
    node_states = conn.execute(
        "SELECT node_id, status, output_kind FROM node_states WHERE job_id = ? "
        "ORDER BY id",
        (ids["queued_job"],),
    ).fetchall()
    assert [(row["node_id"], row["status"]) for row in node_states] == [
        ("trigger", "pending"),
        ("s1", "pending"),
        ("s2", "pending"),
    ]
    assert [row["output_kind"] for row in node_states] == ["json", "text", "text"]

    # running/review linear jobs drain on the shim: untouched.
    for key in ("running_job", "review_job"):
        row = conn.execute(
            "SELECT engine, graph, steps_state FROM jobs WHERE id = ?",
            (ids[key],),
        ).fetchone()
        assert row["engine"] == "linear"
        assert row["graph"] is None
        assert json.loads(row["steps_state"])
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM node_states WHERE job_id IN (?, ?)",
            (ids["running_job"], ids["review_job"]),
        ).fetchone()[0]
        == 0
    )

    # Schedules are not touched: spawn keys off graph presence from here on.
    assert (
        tuple(
            conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (ids["schedule"],)
            ).fetchone()
        )
        == schedule_before
    )


def test_v66_is_idempotent(tmp_path: Path):
    db_path = tmp_path / "linear-twice.db"
    conn = connect(db_path)
    init_db(conn, [], None, None)
    run_migrations(conn, str(db_path))
    ids = _plant_pre_66_linear_rows(conn)
    conn.execute("DELETE FROM schema_migrations WHERE version >= 66")
    conn.commit()
    assert run_migrations(conn, str(db_path)) == [66, 67]
    snapshot = (
        conn.execute(
            "SELECT graph FROM workflows WHERE id = ?", (ids["linear_workflow"],)
        ).fetchone()["graph"],
        conn.execute(
            "SELECT graph FROM jobs WHERE id = ?", (ids["queued_job"],)
        ).fetchone()["graph"],
        conn.execute("SELECT COUNT(*) FROM node_states").fetchone()[0],
    )

    assert run_migrations(conn, str(db_path)) == []
    assert (
        conn.execute(
            "SELECT graph FROM workflows WHERE id = ?", (ids["linear_workflow"],)
        ).fetchone()["graph"],
        conn.execute(
            "SELECT graph FROM jobs WHERE id = ?", (ids["queued_job"],)
        ).fetchone()["graph"],
        conn.execute("SELECT COUNT(*) FROM node_states").fetchone()[0],
    ) == snapshot


def _plant_pre_67_script_graphs(conn: sqlite3.Connection) -> dict[str, int]:
    """Stored graphs with script nodes, a clean agent-only graph, and one
    unparseable graph — the fleet migration 67 must sort through."""
    script_workflow_id = conn.execute(
        "INSERT INTO workflows(name, graph, steps, inputs) VALUES (?, ?, '[]', '[]')",
        (
            "Script plan",
            json.dumps(
                {
                    "nodes": [
                        {
                            "id": "start",
                            "type": "trigger",
                            "name": "Start",
                            "output_kind": "json",
                        },
                        {
                            "id": "fetch",
                            "type": "script",
                            "name": "Fetch",
                            "command": "scripts/fetch.sh",
                            "args": ["{{site}}", "--fast"],
                            "output_kind": "json",
                            "review_required": True,
                        },
                        {
                            "id": "report",
                            "type": "agent",
                            "name": "Report",
                            "instruction": "write it",
                        },
                    ],
                    "edges": [
                        {"from": "start", "to": "fetch"},
                        {"from": "fetch", "to": "report"},
                    ],
                }
            ),
        ),
    ).lastrowid
    script_job_id = conn.execute(
        "INSERT INTO jobs(title, status, engine, graph) "
        "VALUES (?, 'queued', 'graph', ?)",
        (
            "Script job",
            json.dumps(
                {
                    "nodes": [
                        {
                            "id": "count",
                            "type": "script",
                            "name": "Count",
                            "command": "seo/count.py",
                        }
                    ],
                    "edges": [],
                }
            ),
        ),
    ).lastrowid
    clean_job_id = conn.execute(
        "INSERT INTO jobs(title, status, engine, graph) "
        "VALUES (?, 'queued', 'graph', ?)",
        (
            "Clean job",
            json.dumps(
                {
                    "nodes": [
                        {"id": "a", "type": "agent", "name": "A", "instruction": "do a"}
                    ],
                    "edges": [],
                }
            ),
        ),
    ).lastrowid
    corrupt_workflow_id = conn.execute(
        "INSERT INTO workflows(name, graph, steps, inputs) VALUES (?, ?, '[]', '[]')",
        ("Corrupt plan", "{not json"),
    ).lastrowid
    return {
        "script_workflow": int(script_workflow_id),
        "script_job": int(script_job_id),
        "clean_job": int(clean_job_id),
        "corrupt_workflow": int(corrupt_workflow_id),
    }


def test_v67_converts_script_nodes_to_agent_nodes(tmp_path: Path):
    db_path = tmp_path / "script-nodes.db"
    conn = connect(db_path)
    init_db(conn, [], None, None)
    run_migrations(conn, str(db_path))
    ids = _plant_pre_67_script_graphs(conn)
    clean_before = conn.execute(
        "SELECT graph FROM jobs WHERE id = ?", (ids["clean_job"],)
    ).fetchone()["graph"]
    conn.execute("DELETE FROM schema_migrations WHERE version >= 67")
    conn.commit()

    assert run_migrations(conn, str(db_path)) == [67]

    # A script node becomes an agent node: same identity and contract, the
    # instruction carries the script invocation, command/args are gone.
    graph = json.loads(
        conn.execute(
            "SELECT graph FROM workflows WHERE id = ?", (ids["script_workflow"],)
        ).fetchone()["graph"]
    )
    fetch = graph["nodes"][1]
    assert fetch["type"] == "agent"
    assert fetch["id"] == "fetch"
    assert fetch["name"] == "Fetch"
    assert fetch["output_kind"] == "json"
    assert fetch["review_required"] is True
    assert fetch["instruction"] == (
        "Run the saved script `scripts/fetch.sh` with arguments: {{site}} --fast "
        "and report what it prints."
    )
    assert "command" not in fetch
    assert "args" not in fetch
    # Edges and the other nodes are untouched.
    assert graph["edges"] == [
        {"from": "start", "to": "fetch"},
        {"from": "fetch", "to": "report"},
    ]
    assert graph["nodes"][0]["type"] == "trigger"
    assert graph["nodes"][2]["type"] == "agent"

    # No args → no arguments clause; the stored spelling canonicalizes.
    job_graph = json.loads(
        conn.execute(
            "SELECT graph FROM jobs WHERE id = ?", (ids["script_job"],)
        ).fetchone()["graph"]
    )
    assert job_graph["nodes"][0]["instruction"] == (
        "Run the saved script `scripts/seo/count.py` and report what it prints."
    )

    # Graphs without script nodes stay byte-identical; unparseable JSON is
    # skipped, not fatal.
    assert (
        conn.execute(
            "SELECT graph FROM jobs WHERE id = ?", (ids["clean_job"],)
        ).fetchone()["graph"]
        == clean_before
    )
    assert (
        conn.execute(
            "SELECT graph FROM workflows WHERE id = ?", (ids["corrupt_workflow"],)
        ).fetchone()["graph"]
        == "{not json"
    )

    # Idempotent: a second application finds no script nodes and changes nothing.
    snapshot = conn.execute(
        "SELECT graph FROM workflows WHERE id = ?", (ids["script_workflow"],)
    ).fetchone()["graph"]
    _convert_script_nodes_to_agent(conn)
    assert (
        conn.execute(
            "SELECT graph FROM workflows WHERE id = ?", (ids["script_workflow"],)
        ).fetchone()["graph"]
        == snapshot
    )


def _reshape_runs_and_restore_focus_column(conn):
    """Stand-in for the real chain: reshape `runs`, then add the missing column.

    The paired RENAME COLUMN is what forces SQLite to reparse the whole schema —
    the step a stale trigger used to make fail.
    """
    conn.execute("ALTER TABLE runs RENAME COLUMN continuation_count TO _tmp_count")
    conn.execute("ALTER TABLE runs RENAME COLUMN _tmp_count TO continuation_count")
    conn.execute(
        "ALTER TABLE runs ADD COLUMN focus_epoch_id "
        "INTEGER REFERENCES master_focus_epochs(id) ON DELETE SET NULL"
    )


def test_legacy_db_upgrades_despite_schema_trigger_ahead_of_its_column(
    tmp_path: Path,
):
    """A trigger installed ahead of the column it names must not block the chain.

    Releases before the SCHEMA/trigger split applied `db.SCHEMA` wholesale to
    existing databases. `CREATE TABLE IF NOT EXISTS` was a no-op there, but
    `CREATE TRIGGER IF NOT EXISTS` was not, so the database ended up carrying a
    trigger whose body named a column the pending migrations had yet to add.
    SQLite accepts that at CREATE time and fails the next schema reparse instead
    — the first ALTER TABLE a migration runs — so startup aborted before the
    chain could repair anything.
    """
    db_path = tmp_path / "legacy-trigger.db"
    conn = connect(db_path)
    init_db(conn, [], None, None)
    run_migrations(conn, str(db_path))

    # Rewind `runs` to its pre-focus_epoch_id shape, then put the trigger that
    # references that column back — exactly the state the old path produced, and
    # only reachable in this order because DROP COLUMN reparses the schema too.
    focus_trigger = str(
        conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'runs_master_focus_insert'"
        ).fetchone()[0]
    )
    for name in (
        "runs_focus_epoch_immutable",
        "runs_master_focus_insert",
        "messages_master_focus_insert",
        "messages_master_focus_run_update",
    ):
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute("ALTER TABLE runs DROP COLUMN focus_epoch_id")
    conn.execute(focus_trigger)

    next_version = max(m[0] for m in MIGRATIONS) + 1
    applied = run_migrations(
        conn,
        str(db_path),
        migrations=[
            (next_version, "reshape runs", _reshape_runs_and_restore_focus_column)
        ],
    )

    assert applied == [next_version]
    assert "focus_epoch_id" in {
        row[1] for row in conn.execute("PRAGMA table_info(runs)")
    }
    # The withheld trigger is back now that its column exists again.
    assert "runs_master_focus_insert" in {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
    }


def test_table_rebuild_keeps_referencing_foreign_keys_pointing_at_the_real_table(
    tmp_path: Path,
):
    """Rebuild migrations must not drag other tables' REFERENCES along.

    Migration 55 renames `master_projections` aside, recreates it under the
    original name, copies, then drops the temporary. Modern SQLite rewrites
    referencing tables to follow that rename, so
    `task_projection_outbox.projection_id` ended up bound to the temporary name
    that was dropped moments later. `PRAGMA foreign_keys = OFF` does not suppress
    the rewrite; only legacy rename semantics do. A fresh install never notices
    because the migration early-returns on an already-current table.
    """
    db_path = tmp_path / "rebuild.db"
    conn = connect(db_path)
    init_db(conn, [], None, None)
    run_migrations(conn, str(db_path))

    current_sql = str(
        conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'master_projections'"
        ).fetchone()[0]
    )
    assert "master.decision.resolved" in current_sql

    # Rewind master_projections to its pre-55 shape so the migration really runs.
    # The fixture rebuild itself uses legacy rename semantics, so the outbox
    # starts out correctly bound — the assertion below is about migration 55.
    pre_55_sql = current_sql.replace("    'master.decision.resolved',\n", "").replace(
        "      'master.decision.resolved',\n", ""
    )
    assert "master.decision.resolved" not in pre_55_sql
    conn.execute("PRAGMA legacy_alter_table = ON")
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("ALTER TABLE master_projections RENAME TO master_projections_pre55")
    conn.execute(pre_55_sql)
    conn.execute("DROP TABLE master_projections_pre55")
    conn.execute("PRAGMA legacy_alter_table = OFF")
    conn.execute("PRAGMA foreign_keys = ON")
    assert (
        "references master_projections(id)"
        in str(
            conn.execute(
                "SELECT sql FROM sqlite_master WHERE name = 'task_projection_outbox'"
            ).fetchone()[0]
        ).lower()
    )
    conn.execute("DELETE FROM schema_migrations WHERE version >= 55")

    assert 55 in run_migrations(conn, str(db_path))

    outbox_sql = str(
        conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'task_projection_outbox'"
        ).fetchone()[0]
    ).lower()
    assert "references master_projections(id) on delete set null" in outbox_sql
    assert "_before_decisions" not in outbox_sql
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def _boot(conn: sqlite3.Connection, db_path: Path) -> None:
    """One server start: SCHEMA is applied, then pending migrations run."""
    init_db(conn)
    run_migrations(conn, str(db_path))


def _trigger_bodies(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        str(row["name"]): " ".join(str(row["sql"]).split())
        for row in conn.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger'"
        ).fetchall()
    }


def test_restarting_the_server_does_not_rewrite_any_trigger(tmp_path: Path):
    """SCHEMA's trigger bodies must match what the migrations install.

    ``init_db`` re-applies SCHEMA on *every* start and ``apply_schema_triggers``
    drops and recreates each trigger, while an already-applied migration never
    runs again. A SCHEMA trigger left on an older body therefore silently
    overwrites the migrated one on the second boot and stays wrong forever --
    the shape that broke DELETE /api/jobs/{id} (#149).
    """
    db_path = tmp_path / "restart-triggers.db"
    conn = connect(db_path)
    _boot(conn, db_path)
    after_first = _trigger_bodies(conn)

    _boot(conn, db_path)

    assert _trigger_bodies(conn) == after_first


def test_deleting_a_task_that_already_has_a_tombstone_survives_a_restart(
    tmp_path: Path,
):
    """The #149 repro: the second capture of a Task's recovery tombstone.

    Deleting a job fires ``jobs_archive_recovery_history``, which upserts into
    the tombstone table. When a tombstone already exists the upsert takes its
    DO UPDATE branch, so a tombstone trigger that forbids *every* update -- not
    just an identity change -- aborts the delete with a 500.
    """
    db_path = tmp_path / "delete-task-after-restart.db"
    conn = connect(db_path)
    _boot(conn, db_path)
    conn.execute("INSERT INTO jobs(id, title) VALUES (3, 'Untitled plan')")
    conn.execute(
        "INSERT INTO task_recovery_history_tombstones("
        "job_id, task_session_id, capture_source, deletion_source"
        ") VALUES (3, 7, 'session', 'task_event')"
    )

    _boot(conn, db_path)

    conn.execute("DELETE FROM jobs WHERE id = 3")
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE id = 3").fetchone()[0] == 0
    tombstone = conn.execute(
        "SELECT task_session_id, deletion_source FROM "
        "task_recovery_history_tombstones WHERE job_id = 3"
    ).fetchone()
    assert (tombstone[0], tombstone[1]) == (7, "task_event")


def test_schema_tables_carries_only_statements_an_old_database_can_take():
    """The invariant, stated once: SCHEMA_TABLES runs *before* the migrations.

    `init_db` applies it to existing databases too, where every table is still
    on its pre-migration shape. `CREATE TABLE IF NOT EXISTS` is a harmless no-op
    there, but an index or a trigger naming a column a pending migration has yet
    to add is not - it aborts startup (index: hard error at CREATE; trigger: at
    the next schema reparse). Both kinds are therefore split out and applied
    after the tables have caught up. Anything else added to that script has to
    be safe against a database from any earlier release.
    """
    kinds = re.findall(
        r"^\s*CREATE\s+(TABLE|VIEW|INDEX|UNIQUE\s+INDEX|TRIGGER)\b",
        SCHEMA_TABLES,
        re.IGNORECASE | re.MULTILINE,
    )
    assert sorted({" ".join(kind.upper().split()) for kind in kinds}) == ["TABLE"]


def test_every_schema_index_is_managed_and_targets_a_real_table():
    """No SCHEMA index may drop out of the set apply_schema_indexes manages."""
    declared = re.findall(
        r"CREATE\s+(?:UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?\s*([A-Za-z0-9_]+)",
        SCHEMA,
        re.IGNORECASE,
    )
    managed = {name for name, _, _ in _SCHEMA_INDEX_STATEMENTS}
    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS ([A-Za-z0-9_]+)", SCHEMA))

    assert sorted(managed) == sorted(declared)
    assert [
        name for name, table, _ in _SCHEMA_INDEX_STATEMENTS if table not in tables
    ] == []


def test_legacy_db_upgrades_despite_schema_index_ahead_of_its_column(
    tmp_path: Path,
):
    """A pre-existing database must boot through an index on a new column.

    This is the mirror of the trigger case above, and it took the live instance
    down on deploy: #158 added `attention_items.item_key` in migration 63 and
    declared `uq_attention_item_key` on it in SCHEMA. `init_db` runs SCHEMA
    before `run_migrations`, so on any database that already existed the index
    was created against a table without the column and startup died with
    `no such column: item_key`. A fresh database never notices - it creates the
    table with the column in the same script - which is why every disposable
    fixture and CI run stayed green.
    """
    db_path = tmp_path / "legacy-index.db"
    conn = connect(db_path)
    init_db(conn, [], None, None)
    run_migrations(conn, str(db_path))

    # Rewind to a real pre-63 install: the ledger columns and the objects that
    # depend on them are gone, and the chain is recorded one version short.
    conn.execute("DROP TRIGGER IF EXISTS attention_items_item_key")
    conn.execute("DROP INDEX IF EXISTS uq_attention_item_key")
    conn.execute("DROP INDEX IF EXISTS idx_attention_unread")
    for column in ("item_key", "severity", "body", "detail_json", "requires_action", "read_at"):
        conn.execute(f"ALTER TABLE attention_items DROP COLUMN {column}")
    conn.execute(
        "INSERT INTO attention_items(kind, title, status, source_key) "
        "VALUES ('master_budget', 'Master unattended work stopped', 'open', 'k')"
    )
    conn.execute("DELETE FROM schema_migrations WHERE version >= 63")
    conn.close()

    # Boot exactly the way the server does: reopen, init_db, then migrate.
    conn = connect(db_path)
    init_db(conn, [], None, None)
    applied = run_migrations(conn, str(db_path))

    assert 63 in applied
    row = conn.execute("SELECT * FROM attention_items").fetchone()
    assert row["item_key"] == f"attention:{row['id']}"
    objects = {
        str(name)
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('index', 'trigger')"
        )
    }
    assert "uq_attention_item_key" in objects
    assert "idx_attention_unread" in objects
    assert "attention_items_item_key" in objects


def test_a_booted_database_carries_every_index_schema_declares(tmp_path: Path):
    """Deferring an index must never mean silently losing it.

    Catches the other half of the class: an index that could not be created
    before the migrations and is then never created after them either.
    """
    db_path = tmp_path / "indexes.db"
    conn = connect(db_path)
    init_db(conn, [], None, None)
    run_migrations(conn, str(db_path))

    present = {
        str(name)
        for (name,) in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND name IS NOT NULL"
        )
    }
    declared = {name for name, _, _ in _SCHEMA_INDEX_STATEMENTS}

    assert declared - present == set()


def test_every_schema_trigger_is_managed_and_targets_a_real_table():
    """No SCHEMA trigger may drop out of the set apply_schema_triggers manages.

    A trigger is only kept in step with the migrations while it is recognised
    *and* its target table resolves. Prose around the header used to break both
    -- a leading comment hid the CREATE, and an "on" inside that prose was read
    as the target table -- leaving the trigger uninstalled and any older body in
    the database untouched.
    """
    declared = re.findall(
        r"CREATE\s+TRIGGER\s+(?:IF\s+NOT\s+EXISTS\s+)?\s*([A-Za-z0-9_]+)",
        SCHEMA,
        re.IGNORECASE,
    )
    managed = {name for name, _, _ in _SCHEMA_TRIGGER_STATEMENTS}
    tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS ([A-Za-z0-9_]+)", SCHEMA))

    assert sorted(managed) == sorted(declared)
    assert [
        name for name, table, _ in _SCHEMA_TRIGGER_STATEMENTS if table not in tables
    ] == []
