#!/usr/bin/env python3
"""mnemosyne_temporal_hygiene.py - Bi-Temporal Validity & Contradiction Audit Tool for Mnemosyne.

Audits and repairs:
1. Expired Active Memories: Memories where valid_until has passed but superseded_by is not set.
2. Contradiction Clashes: Active facts (superseded_by IS NULL) sharing the same subject + predicate with conflicting objects.
3. Graph Edge Hygiene: Invalid, negative-weight, or self-referential graph edges.

In --repair mode, closes validity windows on outdated facts and preserves audit trail.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
import sqlite3
import sys
from typing import Any, Dict, List, Tuple

NOISE_SUBJECTS = (
    "this", "that", "it", "everything", "something",
    "anything", "what", "here", "there", "none",
)


def resolve_db_path() -> str:
    """Resolves Mnemosyne SQLite DB path dynamically for container and host runtimes."""
    env_path = os.environ.get("MNEMOSYNE_DB_PATH")
    if env_path and os.path.isfile(env_path):
        return env_path
    candidates = [
        "/opt/data/data/mnemosyne.db",                      # Standalone odin_mnemosyne container
        "/opt/data/.hermes/mnemosyne/data/mnemosyne.db",  # Hermes container (Phase 1)
        "/opt/odin/mnemosyne/data/mnemosyne.db",          # Gaia host
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    raise FileNotFoundError("Could not find mnemosyne.db in standard container or host paths.")


def _fetch_expired_memories(cursor: sqlite3.Cursor, now_iso: str) -> List[Tuple[Any, ...]]:
    cursor.execute(
        """
        SELECT id, content, valid_until, timestamp
        FROM working_memory
        WHERE valid_until IS NOT NULL AND valid_until != ''
          AND valid_until < ?
          AND (superseded_by IS NULL OR superseded_by = '')
        """,
        (now_iso,),
    )
    return cursor.fetchall()


def _fetch_contradiction_clashes(cursor: sqlite3.Cursor) -> List[Tuple[Any, ...]]:
    cursor.execute(
        """
        SELECT f1.id, f1.subject, f1.predicate, f1.object, f1.updated_at,
               f2.id, f2.subject, f2.predicate, f2.object, f2.updated_at
        FROM consolidated_facts f1
        JOIN consolidated_facts f2
          ON LOWER(f1.subject) = LOWER(f2.subject)
         AND LOWER(f1.predicate) = LOWER(f2.predicate)
         AND f1.id < f2.id
         AND LOWER(f1.object) != LOWER(f2.object)
        WHERE f1.superseded_by IS NULL AND f2.superseded_by IS NULL
          AND LOWER(f1.subject) NOT IN (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        NOISE_SUBJECTS,
    )
    return cursor.fetchall()


def _fetch_invalid_edges(cursor: sqlite3.Cursor) -> List[Tuple[Any, ...]]:
    cursor.execute(
        "SELECT id, source, target, edge_type, weight FROM graph_edges WHERE weight <= 0 OR source = target"
    )
    return cursor.fetchall()


def _apply_repairs(
    cursor: sqlite3.Cursor,
    expired: List[Tuple[Any, ...]],
    clashes: List[Tuple[Any, ...]],
    bad_edges: List[Tuple[Any, ...]],
) -> Tuple[int, int, int]:
    for exp_id, _, _, _ in expired:
        cursor.execute(
            "UPDATE working_memory SET superseded_by = 'EXPIRED_BY_TEMPORAL_AUDIT' WHERE id = ?",
            (exp_id,),
        )
    for id1, _, _, _, ts1, id2, _, _, _, ts2 in clashes:
        older_id, newer_id = (id1, id2) if str(ts1 or "") < str(ts2 or "") else (id2, id1)
        cursor.execute(
            "UPDATE consolidated_facts SET superseded_by = ? WHERE id = ? AND superseded_by IS NULL",
            (newer_id, older_id),
        )
    for edge_id, _, _, _, _ in bad_edges:
        cursor.execute("DELETE FROM graph_edges WHERE id = ?", (edge_id,))
    return len(expired), len(clashes), len(bad_edges)


def _format_audit_report(
    resolved_db: str,
    repair: bool,
    expired: List[Tuple[Any, ...]],
    clashes: List[Tuple[Any, ...]],
    bad_edges: List[Tuple[Any, ...]],
    repaired: Tuple[int, int, int],
) -> Dict[str, Any]:
    repaired_expired, repaired_clashes, repaired_edges = repaired
    return {
        "status": "ok",
        "database": resolved_db,
        "mode": "repair" if repair else "audit",
        "expired_active_memories": {
            "count": len(expired),
            "repaired": repaired_expired,
            "sample": [{"id": m[0], "valid_until": m[2], "preview": m[1][:80]} for m in expired[:5]],
        },
        "contradiction_clashes": {
            "count": len(clashes),
            "repaired": repaired_clashes,
            "sample": [
                {
                    "subject": c[1],
                    "predicate": c[2],
                    "fact_a": f"{c[0]}: {c[3]} ({c[4]})",
                    "fact_b": f"{c[5]}: {c[8]} ({c[9]})",
                }
                for c in clashes[:5]
            ],
        },
        "invalid_edges": {"count": len(bad_edges), "repaired": repaired_edges},
    }


def audit_temporal_hygiene(db_path: str = "", repair: bool = False) -> Dict[str, Any]:
    """Audits and optionally repairs bi-temporal fact validity in Mnemosyne."""
    resolved_db = db_path or resolve_db_path()
    conn = sqlite3.connect(resolved_db)
    try:
        cursor = conn.cursor()
        now_iso = datetime.now(timezone.utc).isoformat()
        expired = _fetch_expired_memories(cursor, now_iso)
        clashes = _fetch_contradiction_clashes(cursor)
        bad_edges = _fetch_invalid_edges(cursor)
        repaired = _apply_repairs(cursor, expired, clashes, bad_edges) if repair else (0, 0, 0)
        if repair:
            conn.commit()
    finally:
        conn.close()
    return _format_audit_report(resolved_db, repair, expired, clashes, bad_edges, repaired)


def _print_report(res: Dict[str, Any], repair: bool) -> None:
    print("\nMnemosyne Bi-Temporal Validity & Contradiction Audit Report")
    print("=" * 65)
    print(f"Database: {res['database']}\nMode:     {res['mode'].upper()}")
    print("-" * 65)
    exp = res["expired_active_memories"]
    print(f"Expired Active Memories:  {exp['count']} found (Repaired: {exp['repaired']})")
    for sample in exp["sample"]:
        print(f"  - [{sample['id']}] Expired: {sample['valid_until']} | {sample['preview']}")
    clash = res["contradiction_clashes"]
    print(f"\nContradiction Clashes:    {clash['count']} found (Repaired: {clash['repaired']})")
    for sample in clash["sample"]:
        print(f"  - Entity: '{sample['subject']}' | Predicate: '{sample['predicate']}'")
        print(f"    * A: {sample['fact_a']}\n    * B: {sample['fact_b']}")
    edge = res["invalid_edges"]
    print(f"\nInvalid Graph Edges:      {edge['count']} found (Repaired: {edge['repaired']})")
    print("=" * 65)
    has_issues = exp["count"] > 0 or clash["count"] > 0 or edge["count"] > 0
    msg = "\nNotice: Run with --repair to close expired facts and supersede clashes.\n"
    print(msg if not repair and has_issues else "\nTemporal knowledge state is clean.\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Bi-Temporal Validity & Contradiction Audit Tool for Mnemosyne")
    parser.add_argument("--repair", action="store_true", default=False, help="Automatically close expired facts and resolve clashes")
    parser.add_argument("--db-path", default="", help="Explicit path to mnemosyne.db")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output raw JSON report")
    args = parser.parse_args()

    try:
        res = audit_temporal_hygiene(db_path=args.db_path, repair=args.repair)
    except Exception as exc:
        sys.stderr.write(f"ERROR: Temporal hygiene audit failed: {exc}\n")
        sys.exit(1)

    if args.as_json:
        print(json.dumps(res, indent=2))
        return
    _print_report(res, repair=args.repair)


if __name__ == "__main__":
    main()
