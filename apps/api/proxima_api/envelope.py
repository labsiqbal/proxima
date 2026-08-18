"""Typed result envelopes for graph workflow nodes.

Agent proposes, code disposes: a node agent ends its reply with one fenced
```` ```proxima-envelope ```` block holding a JSON object, and the graph
advancer — not the agent's prose — decides whether the node succeeded,
failed, is blocked, or needs an owner decision. Everything outside the block
stays human-facing prose (messages). The delivery is runner-agnostic: any
runner that can write text can emit the envelope, so no protocol change is
needed.

The envelope shape taught to node agents:

```json
{
  "outcome": "succeeded" | "failed" | "blocked" | "decision_needed",
  "summary": "<=2 sentences, human language, for the owner",
  "files_modified": ["rel/path", "..."],
  "outputs": "<the typed value the node's output contract declares>",
  "question": "..."          // required when outcome is decision_needed
}
```

This module is pure functions over strings/dicts, so it is trivially
unit-testable; persistence happens only through
``state.guarded_node_transition``.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

ENVELOPE_FENCE = "proxima-envelope"
ENVELOPE_OUTCOMES = ("succeeded", "failed", "blocked", "decision_needed")
# The code-determined verdict for a typed (json/artifact-ref) reply that
# carries no parseable envelope. Counted as a contract failure, unlike an
# honest agent-reported failure.
MISSING_ENVELOPE = "missing_envelope"

_FENCE_RE = re.compile(r"```proxima-envelope\s*\n(.*?)```", re.DOTALL)
_SUMMARY_LIMIT = 500


@dataclass
class Envelope:
    """One parsed node-result envelope."""

    outcome: str
    summary: str = ""
    outputs: Any = None
    files_modified: list[str] = field(default_factory=list)
    question: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "summary": self.summary,
            "outputs": self.outputs,
            "files_modified": list(self.files_modified),
            "question": self.question,
        }


def parse_envelope(text: str) -> Envelope | None:
    """The envelope in a node reply: the LAST fenced proxima-envelope block.

    Returns None when there is no block or the block is not a well-shaped
    envelope — what that means is the caller's decision, not the agent's.
    """
    blocks = _FENCE_RE.findall(text or "")
    if not blocks:
        return None
    try:
        raw = json.loads(blocks[-1])
    except json.JSONDecodeError:
        return None
    if not isinstance(raw, dict):
        return None
    outcome = raw.get("outcome")
    if outcome not in ENVELOPE_OUTCOMES:
        return None
    summary = raw.get("summary")
    question = raw.get("question")
    files = raw.get("files_modified")
    if summary is not None and not isinstance(summary, str):
        return None
    if question is not None and not isinstance(question, str):
        return None
    if files is not None and (
        not isinstance(files, list) or not all(isinstance(item, str) for item in files)
    ):
        return None
    return Envelope(
        outcome=str(outcome),
        summary=summary or "",
        outputs=raw.get("outputs"),
        files_modified=list(files or []),
        question=question,
    )


def implicit_text_envelope(text: str) -> Envelope:
    """Compatibility wrap: a kind=text reply with no envelope still succeeds.

    Old workflows predate the envelope contract; their whole reply becomes
    the node output, exactly as it did before envelopes existed.
    """
    stripped = text.strip()
    return Envelope(
        outcome="succeeded",
        summary=stripped[:_SUMMARY_LIMIT],
        outputs=stripped,
    )


def missing_envelope_failure() -> Envelope:
    """The code's verdict for a typed (json/artifact-ref) reply with no envelope."""
    return Envelope(
        outcome="failed",
        summary=(
            f"{MISSING_ENVELOPE}: reply had no parseable "
            f"```{ENVELOPE_FENCE} block"
        ),
    )


def render_envelope(envelope: Envelope) -> str:
    """The fenced-block form, for code that must speak the contract itself
    (e.g. the worker turning an empty runner reply into a failure envelope)."""
    return (
        f"```{ENVELOPE_FENCE}\n"
        f"{json.dumps(envelope.as_dict(), ensure_ascii=False, indent=2)}\n"
        "```"
    )
