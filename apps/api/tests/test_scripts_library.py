"""The script library's pure half (T6): header parsing and the catalog the
run preamble and plan slicer inject so agents reuse saved scripts."""
from __future__ import annotations

from pathlib import Path

from proxima_api import scripts_library


# ── header parsing + catalog ─────────────────────────────────────────────


def test_parse_header_reads_labelled_fields_after_a_shebang():
    header = scripts_library.parse_header(
        "#!/usr/bin/env bash\n"
        "# Description: Fetch the sitemap and count URLs\n"
        "# Inputs: site url as arg 1\n"
        "# Outputs: one line with the count\n"
        "echo body\n"
    )
    assert header["description"] == "Fetch the sitemap and count URLs"
    assert header["inputs"] == "site url as arg 1"
    assert header["outputs"] == "one line with the count"


def test_parse_header_falls_back_to_first_comment_line_and_supports_slashes():
    header = scripts_library.parse_header("// counts things fast\nconsole.log(1)\n")
    assert header["description"] == "counts things fast"
    # A code line ends the header: later comments never leak in.
    late = scripts_library.parse_header("x = 1\n# Description: too late\n")
    assert late["description"] == ""


def test_scan_catalog_lists_scripts_with_descriptions(tmp_path: Path):
    root = tmp_path / "project"
    scripts = root / "scripts"
    (scripts / "seo").mkdir(parents=True)
    (scripts / "b-fetch.sh").write_text("# Description: fetch stuff\n", encoding="utf-8")
    (scripts / "seo" / "crawl.py").write_text("# crawls the site\n", encoding="utf-8")
    (scripts / ".hidden.sh").write_text("# Description: nope\n", encoding="utf-8")

    catalog = scripts_library.scan_catalog(scripts)
    assert [entry["rel_path"] for entry in catalog] == ["b-fetch.sh", "seo/crawl.py"]
    assert catalog[0]["description"] == "fetch stuff"
    assert catalog[1]["description"] == "crawls the site"


def test_scan_catalog_without_a_scripts_dir_is_empty(tmp_path: Path):
    assert scripts_library.scan_catalog(tmp_path / "nowhere") == []


def test_catalog_preamble_block_carries_reuse_instruction():
    block = scripts_library.catalog_preamble_block(
        [{"rel_path": "fetch.sh", "description": "fetch stuff"}]
    )
    assert "scripts/fetch.sh — fetch stuff" in block
    assert "REUSING" in block
    # Scripts run inside ordinary agent runs now — the block says so.
    assert "run it from the shell" in block
    empty = scripts_library.catalog_preamble_block([])
    assert "none yet" in empty
    # The authoring convention still teaches agents to grow the library.
    assert "Description" in empty
