"""Library-issued, verifiable collation evidence and review checkpoints.

The library (正文保管处) issues one signed ``collation_evidence`` record per
actual decision — landed, rejected or pending-merge.  Each record is a
self-contained partial proof: it names the receipt, the real operator, the
delegation basis, the chapter version before/after, and the conclusion.  The
external review desk (复核台) consumes these records plus daily checkpoints;
it never reads the library's own state file.
"""
from __future__ import annotations

import hashlib
from typing import Any

from .common import canonical_json, now_iso
from .trust import LocalTrust

EVIDENCE_KIND = "collation_evidence"
CHECKPOINT_KIND = "review_checkpoint"
BASELINE_KIND = "baseline_manifest"
GRANT_KIND = "review_grant"

CONCLUSION_LANDED = "landed"
CONCLUSION_REJECTED = "rejected"
CONCLUSION_PENDING = "pending_merge"


def text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value)).hexdigest()


def short_digest(digest: str | None, keep: int = 12) -> str:
    return (digest or "—")[:keep]


def build_evidence_record(
    trust: LocalTrust,
    *,
    seq: int,
    book_id: str,
    receipt_id: str,
    package_id: str | None,
    cabinet_envelope_id: str | None,
    chapter_id: str,
    conclusion: str,
    mode: str | None,
    base_rev_id: str | None,
    head_rev_id: str | None,
    represented_author: dict[str, Any] | None,
    actual_operator: dict[str, Any] | None,
    delegation: dict[str, Any],
    reason_code: str | None = None,
    reason: str | None = None,
    merge_id: str | None = None,
    reason_codes: list[str] | None = None,
    station_receipt_id: str | None = None,
    before_after: dict[str, Any] | None = None,
    proposed_by: dict[str, Any] | None = None,
    prev_digest: str | None = None,
) -> dict[str, Any]:
    record = {
        "kind": EVIDENCE_KIND,
        "id": f"evi-{seq:04d}",
        "seq": seq,
        "book_id": book_id,
        "issued_at": now_iso(),
        "receipt_id": receipt_id,
        "package_id": package_id,
        "cabinet_envelope_id": cabinet_envelope_id,
        "chapter_id": chapter_id,
        "conclusion": conclusion,
        "mode": mode,
        "base_rev_id": base_rev_id,
        "head_rev_id": head_rev_id,
        "represented_author": represented_author,
        "actual_operator": actual_operator,
        "submitted_on_behalf": bool(
            represented_author
            and actual_operator
            and represented_author.get("id") != actual_operator.get("id")
        ),
        "delegation": delegation,
        "reason_code": reason_code,
        "reason": reason,
        "merge_id": merge_id,
        "reason_codes": list(reason_codes or []),
        "station_receipt_id": station_receipt_id,
        "before_after": before_after,
        "proposed_by": proposed_by,
        "prev_digest": prev_digest,
    }
    return trust.sign("library", record)


def build_checkpoint(
    trust: LocalTrust,
    state: dict[str, Any],
    *,
    day: str,
) -> dict[str, Any]:
    """A cumulative, once-per-day coverage statement over issued evidence."""
    seq = state["next_checkpoint_no"]
    evidence_list = [
        {"id": e["id"], "digest": canonical_digest(e)} for e in state["evidence"]
    ]
    conclusions: dict[str, str] = {}
    for e in state["evidence"]:
        conclusions[e["receipt_id"]] = e["conclusion"]
    heads = {
        cid: chapter["head_rev_id"]
        for cid, chapter in state["book"]["chapters"].items()
    }
    awaiting = [
        m["merge_id"]
        for m in state.get("pending_merges", [])
        if m.get("status") == "awaiting_manual_merge"
    ]
    previous = state["checkpoints"][-1] if state["checkpoints"] else None
    doc = {
        "kind": CHECKPOINT_KIND,
        "id": f"ckpt-{seq:04d}",
        "seq": seq,
        "book_id": state["book"]["id"],
        "day": day,
        "issued_at": now_iso(),
        "evidence": evidence_list,
        "receipt_conclusions": conclusions,
        "chapter_heads": heads,
        "awaiting_merges": awaiting,
        "prev_checkpoint_digest": canonical_digest(previous) if previous else None,
    }
    return trust.sign("library", doc)
