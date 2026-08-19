"""The project container's agent-managed script library (T6).

Scripts are ordinary files in the project's script library folder - resolved
per project through the layout map (prune C4, ``<ops>/scripts`` by default) -
written by agents as normal job output and run by agents from the shell inside
ordinary agent runs. Each starts with a header comment block (Description /
Inputs / Outputs) — there is no separate manifest. This module owns everything
that is pure about them: header parsing and the catalog scan the run preamble
and the plan slicer inject, so agents SEE the library without a tool call.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath

SCRIPTS_DIRNAME = "scripts"
MAX_CATALOG_SCRIPTS = 100
_HEADER_MAX_BYTES = 4096
_DESCRIPTION_MAX = 140
_COMMENT_PREFIXES = ("#", "//")


def parse_header(text: str) -> dict[str, str]:
    """Parse a script's leading comment block into its self-description.

    Recognizes ``Description:`` / ``Inputs:`` / ``Outputs:`` lines (any case)
    inside the first run of comment lines, skipping a shebang. A header with no
    labelled description falls back to its first plain comment line, so a
    minimally-documented script still gets a catalog entry.
    """
    fields = {"description": "", "inputs": "", "outputs": ""}
    labels = {f"{key}:": key for key in fields}
    fallback = ""
    for index, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if index == 0 and stripped.startswith("#!"):
            continue
        prefix = next((p for p in _COMMENT_PREFIXES if stripped.startswith(p)), None)
        if prefix is None:
            if not stripped:
                continue  # blank lines inside the header block are fine
            break  # first code line ends the header
        body = stripped[len(prefix) :].strip()
        lowered = body.lower()
        label = next((l for l in labels if lowered.startswith(l)), None)
        if label is not None:
            fields[labels[label]] = body[len(label) :].strip()
        elif body and not fallback:
            fallback = body
    if not fields["description"]:
        fields["description"] = fallback
    fields["description"] = fields["description"][:_DESCRIPTION_MAX]
    return fields


def scan_catalog(scripts_root: Path) -> list[dict[str, str]]:
    """The library catalog: every script's rel_path + one-line description.

    ``scripts_root`` is the layout-map-resolved script library folder.
    Best-effort and cheap by design — it runs on every preamble build. Sorted
    for a stable prompt; capped so a runaway folder cannot flood the context.
    """
    root = Path(scripts_root)
    if not root.is_dir():
        return []
    entries: list[dict[str, str]] = []
    try:
        files = sorted(p for p in root.rglob("*") if p.is_file())
    except OSError:
        return []
    for path in files:
        if len(entries) >= MAX_CATALOG_SCRIPTS:
            break
        rel = path.relative_to(root).as_posix()
        if any(part.startswith(".") for part in PurePosixPath(rel).parts):
            continue
        try:
            head = path.read_bytes()[:_HEADER_MAX_BYTES].decode("utf-8", errors="ignore")
        except OSError:
            continue
        entries.append({"rel_path": rel, "description": parse_header(head)["description"]})
    return entries


def catalog_preamble_block(catalog: list[dict[str, str]]) -> str:
    """The script-library block injected into the run preamble (T6 #3).

    Mirrors the wiki catalog's move: inline what exists so the agent SEES the
    library without a tool call — reuse awareness is the make-or-break of the
    deterministic-step payoff.
    """
    lines = ["## Script library (scripts/)"]
    if catalog:
        lines.append(
            "This project keeps reusable deterministic scripts in scripts/. Current catalog:"
        )
        lines += [
            f"- {SCRIPTS_DIRNAME}/{entry['rel_path']}"
            + (f" — {entry['description']}" if entry["description"] else "")
            for entry in catalog
        ]
        lines.append(
            "Prefer REUSING or extending one of these scripts over writing a new one."
        )
    else:
        lines.append(
            "This project keeps reusable deterministic scripts in scripts/ (none yet)."
        )
    lines += [
        "When a piece of work is mechanical and repeatable (fetch, convert, check, "
        "publish — anything needing no judgment), save it as a script in scripts/ and "
        "run it from the shell, so future runs re-run it instead of an agent redoing "
        "the work. Start every script with a header comment block: '# Description: …', "
        "'# Inputs: …', '# Outputs: …' (one line each).",
    ]
    return "\n".join(lines)
