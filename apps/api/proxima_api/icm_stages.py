"""ICM stage contracts (model 3): the folder structure IS the execution contract.

A project MAY keep stages under ``<ops>/stages/NN_<slug>/`` — the zero-padded
``NN`` prefix encodes execution order, each stage's ``CONTEXT.md`` declares
Inputs / Process / Outputs, and ``output/`` is the per-stage artifact home
(reviewed by the owner at the stage boundary). Stages are OPTIONAL: a project
without a ``stages/`` folder runs ad-hoc exactly as before, and the run
preamble stays byte-identical.

One stage is active per project. The state lives in the DB (``app_settings``
key ``project:<id>:icm_active_stage``; precedent: layout_map's
``project:<id>:memory_writes``), not on disk — setting it is the owner's
explicit boundary gate and is audit-logged by the routes. Named ``icm_*`` to
stay clear of the workflow "stage" vocabulary (IterateStage).
"""
from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path
from typing import Any

logger = logging.getLogger("proxima.icm_stages")

STAGES_DIRNAME = "stages"
CONTEXT_FILENAME = "CONTEXT.md"
OUTPUT_DIRNAME = "output"
CONTRACT_READ_CAP = 6000
MAX_STAGE_NAME_CHARS = 80

_STAGE_DIR_RE = re.compile(r"^(\d+)_([a-z0-9][a-z0-9_-]*)$")
_NAME_SEP_RE = re.compile(r"[^a-z0-9]+")

CONTEXT_TEMPLATE = """# {name} — ICM stage contract

Declare what this stage reads, does, and produces. Agents working this stage
honor the contract: they read only the declared Inputs and write outputs to
this stage's output/ folder. Durable lessons go to wiki/playbook/.

## Inputs

- 

## Process

- 

## Outputs

- 
"""


class IcmStageError(ValueError):
    """A stage name/slug failed validation (invalid, duplicate, or unknown)."""


def stage_slug(name: str) -> str | None:
    """Derive a stage slug from a human name: lowercase alnum with dash /
    underscore separators; None when nothing usable remains."""
    slug = _NAME_SEP_RE.sub("-", str(name or "").strip().lower()).strip("-_")
    if not slug or len(slug) > MAX_STAGE_NAME_CHARS:
        return None
    return slug


def scan_stages(ops_root: Path) -> list[dict[str, Any]]:
    """Stages under ``<ops>/stages/``, sorted by their NN prefix. A missing
    stages dir is a valid ad-hoc project: an empty list, never an error."""
    base = Path(ops_root) / STAGES_DIRNAME
    try:
        if not base.is_dir() or base.is_symlink():
            return []
        entries = list(base.iterdir())
    except OSError:
        return []
    stages: list[dict[str, Any]] = []
    for entry in entries:
        match = _STAGE_DIR_RE.match(entry.name)
        if match is None:
            continue
        try:
            if not entry.is_dir() or entry.is_symlink():
                continue
        except OSError:
            continue
        stages.append(
            {
                "slug": entry.name,
                "nn": int(match.group(1)),
                "name": match.group(2),
                "has_contract": (entry / CONTEXT_FILENAME).is_file(),
                "has_output": (entry / OUTPUT_DIRNAME).is_dir(),
            }
        )
    stages.sort(key=lambda stage: (stage["nn"], stage["slug"]))
    return stages


def read_contract(
    ops_root: Path, slug: str, cap: int = CONTRACT_READ_CAP
) -> str | None:
    """The stage's CONTEXT.md body, capped; None when missing or unreadable."""
    if not _STAGE_DIR_RE.match(str(slug or "")):
        return None
    f = Path(ops_root) / STAGES_DIRNAME / slug / CONTEXT_FILENAME
    try:
        if not f.is_file():
            return None
        text = f.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return None
    return text[:cap] or None


def contract_context(ops_root: Path, slug: str) -> dict[str, Any] | None:
    """The preamble-ready contract for one stage: absolute path + capped
    content; None when the stage has no readable contract."""
    content = read_contract(ops_root, slug)
    if content is None:
        return None
    return {
        "slug": slug,
        "path": str(Path(ops_root) / STAGES_DIRNAME / slug / CONTEXT_FILENAME),
        "content": content,
    }


def scaffold_stage(ops_root: Path, name: str) -> list[dict[str, Any]]:
    """Create ``stages/NN_<slug>/`` (NN = max+1, zero-padded) with a CONTEXT.md
    template and an output/ folder. Rejects invalid or duplicate names.
    Returns the fresh scan."""
    slug = stage_slug(name)
    if slug is None:
        raise IcmStageError(
            "A stage name needs at least one letter or digit "
            "(letters, digits, dashes, underscores)"
        )
    existing = scan_stages(ops_root)
    if any(stage["name"] == slug for stage in existing):
        raise IcmStageError(f"A stage named {slug!r} already exists")
    nn = max((stage["nn"] for stage in existing), default=0) + 1
    stage_dir = Path(ops_root) / STAGES_DIRNAME / f"{nn:02d}_{slug}"
    try:
        (stage_dir / OUTPUT_DIRNAME).mkdir(parents=True, exist_ok=False)
        (stage_dir / CONTEXT_FILENAME).write_text(
            CONTEXT_TEMPLATE.format(name=str(name).strip()), encoding="utf-8"
        )
    except FileExistsError as exc:
        raise IcmStageError(f"A stage named {slug!r} already exists") from exc
    except OSError as exc:
        raise IcmStageError(f"Could not scaffold the stage: {exc}") from exc
    return scan_stages(ops_root)


def _active_stage_key(project_id: int) -> str:
    return f"project:{int(project_id)}:icm_active_stage"


def active_stage(conn: sqlite3.Connection, project_id: int) -> str | None:
    """The active stage slug (``NN_<slug>``), or None when the project runs
    ad-hoc. A stored slug whose folder later vanished is reported as-is —
    readers fail soft (no readable contract, no injection)."""
    row = conn.execute(
        "SELECT value FROM app_settings WHERE key = ?",
        (_active_stage_key(project_id),),
    ).fetchone()
    value = str(row["value"]).strip() if row else ""
    return value or None


def set_active_stage(
    conn: sqlite3.Connection,
    project_id: int,
    ops_root: Path,
    stage: str | None,
) -> str | None:
    """Set the owner's explicit stage gate; returns the value stored. ``None``
    returns the project to ad-hoc work. A slug must come from the current
    scan (validation precedent: layout_map's project-scoped setters)."""
    if stage is None or not str(stage).strip():
        conn.execute(
            "DELETE FROM app_settings WHERE key = ?",
            (_active_stage_key(project_id),),
        )
        return None
    slug = str(stage).strip()
    if slug not in {entry["slug"] for entry in scan_stages(ops_root)}:
        raise IcmStageError(f"Unknown stage: {slug!r}")
    conn.execute(
        "INSERT INTO app_settings(key, value, updated_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = CURRENT_TIMESTAMP",
        (_active_stage_key(project_id), slug),
    )
    return slug
