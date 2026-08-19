"""ICM stage contracts (model 3): scan/scaffold/active + routes + preamble.

Stages live under ``<ops>/stages/NN_<slug>/`` and are OPTIONAL - a project
without stages must behave exactly as before (empty list payload, no audit
rows, and a byte-identical run preamble).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from proxima_api import graph_context, icm_stages, wiki_memory
from proxima_api.main import create_app


def _settings_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE app_settings(key TEXT PRIMARY KEY, value TEXT, updated_at TEXT)"
    )
    return conn


def _api(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    app = create_app(
        {
            "database_path": str(tmp_path / "api.db"),
            "workspace_root": str(tmp_path / "runtime"),
            "projectctl_path": "/usr/bin/true",
            "link_roots": [str(tmp_path)],
            "start_worker": False,
        }
    )
    api = TestClient(app)
    token = api.post("/auth/auto").json()["token"]
    return api, {"Authorization": f"Bearer {token}"}


def _link(api: TestClient, headers: dict[str, str], root: Path, slug: str):
    roots = api.get("/api/fs/dirs", headers=headers)
    assert roots.status_code == 200, roots.text
    return api.post(
        "/api/projects/link",
        headers=headers,
        json={
            "path": str(root),
            "root_id": roots.json()["root_id"],
            "name": slug,
            "slug": slug,
        },
    )


# ── scan ────────────────────────────────────────────────────────────────


def test_scan_orders_by_nn_and_parses_dir_names(tmp_path: Path):
    stages = tmp_path / "stages"
    (stages / "02_draft" / "output").mkdir(parents=True)
    (stages / "01_research").mkdir(parents=True)
    (stages / "01_research" / "CONTEXT.md").write_text("# contract", encoding="utf-8")
    (stages / "notes.md").write_text("not a stage", encoding="utf-8")
    (stages / "loose").mkdir()  # no NN prefix - not a stage
    (stages / "1_bad").mkdir()  # any NN_ prefix scans; scaffold zero-pads
    scanned = icm_stages.scan_stages(tmp_path)
    assert [s["slug"] for s in scanned] == ["01_research", "1_bad", "02_draft"]
    assert scanned[0] == {
        "slug": "01_research",
        "nn": 1,
        "name": "research",
        "has_contract": True,
        "has_output": False,
    }
    assert scanned[2]["has_output"] is True


def test_scan_missing_stages_dir_is_empty_not_error(tmp_path: Path):
    assert icm_stages.scan_stages(tmp_path) == []


# ── scaffold ────────────────────────────────────────────────────────────


def test_scaffold_creates_template_output_and_increments_nn(tmp_path: Path):
    first = icm_stages.scaffold_stage(tmp_path, "Research")
    assert [s["slug"] for s in first] == ["01_research"]
    second = icm_stages.scaffold_stage(tmp_path, "Draft V2")
    assert [s["slug"] for s in second] == ["01_research", "02_draft-v2"]
    contract = tmp_path / "stages" / "01_research" / "CONTEXT.md"
    body = contract.read_text(encoding="utf-8")
    assert "## Inputs" in body and "## Process" in body and "## Outputs" in body
    assert (tmp_path / "stages" / "01_research" / "output").is_dir()


def test_scaffold_rejects_duplicate_and_invalid_names(tmp_path: Path):
    icm_stages.scaffold_stage(tmp_path, "Research")
    with pytest.raises(icm_stages.IcmStageError):
        icm_stages.scaffold_stage(tmp_path, "research")  # same slug
    with pytest.raises(icm_stages.IcmStageError):
        icm_stages.scaffold_stage(tmp_path, "!!!")  # nothing usable
    with pytest.raises(icm_stages.IcmStageError):
        icm_stages.scaffold_stage(tmp_path, "x" * 200)  # over-long
    # Nothing new was created: still exactly one stage.
    assert [s["slug"] for s in icm_stages.scan_stages(tmp_path)] == ["01_research"]


# ── contract read ───────────────────────────────────────────────────────


def test_read_contract_caps_content(tmp_path: Path):
    stage = tmp_path / "stages" / "01_research"
    stage.mkdir(parents=True)
    (stage / "CONTEXT.md").write_text("x" * 9000, encoding="utf-8")
    assert icm_stages.read_contract(tmp_path, "01_research") == "x" * 6000
    assert icm_stages.read_contract(tmp_path, "01_research", cap=10) == "x" * 10


def test_read_contract_missing_or_bad_slug_is_none(tmp_path: Path):
    assert icm_stages.read_contract(tmp_path, "01_research") is None
    assert icm_stages.read_contract(tmp_path, "../escape") is None
    assert icm_stages.read_contract(tmp_path, "") is None


def test_contract_context_carries_absolute_path(tmp_path: Path):
    stage = tmp_path / "stages" / "01_research"
    stage.mkdir(parents=True)
    (stage / "CONTEXT.md").write_text("# contract", encoding="utf-8")
    ctx = icm_stages.contract_context(tmp_path, "01_research")
    assert ctx == {
        "slug": "01_research",
        "path": str(stage / "CONTEXT.md"),
        "content": "# contract",
    }
    assert icm_stages.contract_context(tmp_path, "02_missing") is None


# ── active stage (app_settings) ─────────────────────────────────────────


def test_active_stage_roundtrip_and_clear(tmp_path: Path):
    icm_stages.scaffold_stage(tmp_path, "Research")
    conn = _settings_conn()
    assert icm_stages.active_stage(conn, 7) is None
    assert icm_stages.set_active_stage(conn, 7, tmp_path, "01_research") == "01_research"
    assert icm_stages.active_stage(conn, 7) == "01_research"
    assert icm_stages.set_active_stage(conn, 7, tmp_path, None) is None
    assert icm_stages.active_stage(conn, 7) is None
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = 'project:7:icm_active_stage'"
    ).fetchone()
    assert row is None  # clearing removes the row, not just the value


def test_active_stage_rejects_slug_outside_the_scan(tmp_path: Path):
    icm_stages.scaffold_stage(tmp_path, "Research")
    conn = _settings_conn()
    with pytest.raises(icm_stages.IcmStageError):
        icm_stages.set_active_stage(conn, 7, tmp_path, "99_nope")
    with pytest.raises(icm_stages.IcmStageError):
        icm_stages.set_active_stage(conn, 7, tmp_path, "research")  # not the dir slug
    assert icm_stages.active_stage(conn, 7) is None


# ── routes ──────────────────────────────────────────────────────────────


def test_routes_list_scaffold_and_set_active(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    api, headers = _api(tmp_path)
    assert _link(api, headers, root, "proj").status_code == 201

    empty = api.get("/api/projects/proj/stages", headers=headers)
    assert empty.status_code == 200
    assert empty.json() == {"stages": [], "active": None}

    created = api.post(
        "/api/projects/proj/stages", headers=headers, json={"name": "Research"}
    )
    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["active"] is None  # scaffolding never flips the gate
    assert [s["slug"] for s in payload["stages"]] == ["01_research"]
    assert payload["stages"][0]["has_contract"] is True
    assert payload["stages"][0]["has_output"] is True

    gate = api.put(
        "/api/projects/proj/stages/active",
        headers=headers,
        json={"stage": "01_research"},
    )
    assert gate.status_code == 200, gate.text
    assert gate.json()["active"] == "01_research"

    cleared = api.put(
        "/api/projects/proj/stages/active", headers=headers, json={"stage": None}
    )
    assert cleared.status_code == 200
    assert cleared.json() == {"stages": payload["stages"], "active": None}


def test_routes_reject_invalid_duplicate_and_unknown(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    api, headers = _api(tmp_path)
    assert _link(api, headers, root, "proj").status_code == 201
    api.post("/api/projects/proj/stages", headers=headers, json={"name": "Research"})

    duplicate = api.post(
        "/api/projects/proj/stages", headers=headers, json={"name": "research"}
    )
    assert duplicate.status_code == 422
    invalid = api.post(
        "/api/projects/proj/stages", headers=headers, json={"name": "!!!"}
    )
    assert invalid.status_code == 422
    unknown = api.put(
        "/api/projects/proj/stages/active", headers=headers, json={"stage": "99_nope"}
    )
    assert unknown.status_code == 422
    missing = api.get("/api/projects/nope/stages", headers=headers)
    assert missing.status_code == 404


def test_set_active_is_audit_logged_from_to(tmp_path: Path):
    root = tmp_path / "proj"
    root.mkdir()
    api, headers = _api(tmp_path)
    assert _link(api, headers, root, "proj").status_code == 201
    api.post("/api/projects/proj/stages", headers=headers, json={"name": "Research"})
    api.post("/api/projects/proj/stages", headers=headers, json={"name": "Draft"})

    api.put(
        "/api/projects/proj/stages/active",
        headers=headers,
        json={"stage": "01_research"},
    )
    api.put(
        "/api/projects/proj/stages/active",
        headers=headers,
        json={"stage": "02_draft"},
    )
    api.put(
        "/api/projects/proj/stages/active", headers=headers, json={"stage": None}
    )
    # A no-op re-set is not a transition and stays out of the log.
    api.put(
        "/api/projects/proj/stages/active", headers=headers, json={"stage": None}
    )

    rows = api.app.state.db.execute(
        "SELECT target_id, metadata FROM audit_log "
        "WHERE action = 'icm_stage.set_active' ORDER BY id"
    ).fetchall()
    assert [row["target_id"] for row in rows] == ["proj", "proj", "proj"]
    assert [json.loads(row["metadata"]) for row in rows] == [
        {"from": None, "to": "01_research"},
        {"from": "01_research", "to": "02_draft"},
        {"from": "02_draft", "to": None},
    ]


# ── preamble injection ──────────────────────────────────────────────────


def test_preamble_injects_the_active_stage_contract(tmp_path: Path):
    root = tmp_path / "wiki"
    root.mkdir()
    ops = tmp_path / "ops"
    stage = ops / "stages" / "01_research"
    stage.mkdir(parents=True)
    (stage / "CONTEXT.md").write_text(
        "## Inputs\n- brief.md\n\n## Process\n- read\n\n## Outputs\n- notes",
        encoding="utf-8",
    )
    contract = icm_stages.contract_context(ops, "01_research")
    preamble = wiki_memory.build_run_preamble(
        "P", "p", root, stage_contract=contract
    )
    assert preamble is not None
    assert "### Stage contract (ICM)" in preamble
    assert str(stage / "CONTEXT.md") in preamble
    assert "## Inputs" in preamble
    assert "stages/01_research/output/" in preamble
    assert "wiki/playbook/" in preamble


def test_preamble_is_byte_identical_without_an_active_stage(tmp_path: Path):
    """Ad-hoc projects (no active stage -> no contract) get the exact prompt
    they got before model 3: the section must not alter a single byte."""
    root = tmp_path / "wiki"
    root.mkdir()
    (root / "index.md").write_text("# Notes\n\n- [[a]]: A", encoding="utf-8")
    baseline = wiki_memory.build_run_preamble("P", "p", root)
    assert baseline == wiki_memory.build_run_preamble(
        "P", "p", root, stage_contract=None
    )
    # The runner-side resolution for an ad-hoc project yields None too.
    assert icm_stages.contract_context(tmp_path, "01_research") is None


# ── Knowledge allowlist ─────────────────────────────────────────────────


def test_knowledge_allowlist_covers_stage_contracts_but_not_output():
    allowed = graph_context._knowledge_path_allowed
    assert allowed("stages/01_research/CONTEXT.md") is True
    assert allowed("stages/02_draft/notes.md") is True
    assert allowed("stages/01_research/output/result.md") is False
    assert allowed("stages/01_research/output/deep/result.md") is False
    assert allowed("stages/01_research/output/result.txt") is False
    assert allowed("stages/01_research/scratch.txt") is False
