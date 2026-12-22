#!/usr/bin/env python3
"""mnemosyne_associative.py - HippoRAG-Style Associative Memory Recall via Personalized PageRank (PPR).

Performs single-step multi-hop associative recall over Mnemosyne's knowledge graph
(graph_edges + consolidated_facts) in pure Python standard library (<60ms latency, zero extra packages).

Eliminates the 'tunnel vision' of flat vector similarity search by spreading activation
from query entities across connected infrastructure and task nodes.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import json
import os
import sqlite3
import sys
import time
from typing import Any, Dict, List, Set, Tuple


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


def _add_undirected_edge(
    adj: Dict[str, Dict[str, float]],
    nodes: Set[str],
    u: str,
    v: str,
    weight: float,
) -> None:
    adj[u][v] = max(adj[u].get(v, 0.0), weight)
    adj[v][u] = max(adj[v].get(u, 0.0), weight)
    nodes.add(u)
    nodes.add(v)


def _load_graph(cursor: sqlite3.Cursor) -> Tuple[Dict[str, Dict[str, float]], Set[str]]:
    adj: Dict[str, Dict[str, float]] = defaultdict(dict)
    nodes: Set[str] = set()

    cursor.execute("SELECT source, target, weight FROM graph_edges WHERE weight > 0")
    for src, tgt, w in cursor.fetchall():
        _add_undirected_edge(adj, nodes, src, tgt, float(w or 1.0))

    cursor.execute(
        "SELECT id, subject, object, confidence FROM consolidated_facts WHERE superseded_by IS NULL"
    )
    for fact_id, subj, obj, conf in cursor.fetchall():
        if not subj or not obj:
            continue
        score = float(conf or 1.0)
        _add_undirected_edge(adj, nodes, subj, obj, score)
        _add_undirected_edge(adj, nodes, subj, fact_id, score)
    return adj, nodes


def _build_transitions(adj: Dict[str, Dict[str, float]]) -> Dict[str, Dict[str, float]]:
    trans: Dict[str, Dict[str, float]] = {}
    for u, neighbors in adj.items():
        total_w = sum(neighbors.values())
        trans[u] = {v: w / total_w for v, w in neighbors.items()} if total_w > 0 else {}
    return trans


def _find_seed_nodes(
    cursor: sqlite3.Cursor,
    nodes: Set[str],
    query_terms: List[str],
) -> Set[str]:
    seeds: Set[str] = set()
    cleaned_terms = [t.lower().strip() for t in query_terms if t.strip()]
    for term in cleaned_terms:
        seeds.update(node for node in nodes if term in node.lower())
    if seeds:
        return seeds
    return _find_fts_seeds(cursor, nodes, query_terms)


def _find_fts_seeds(
    cursor: sqlite3.Cursor,
    nodes: Set[str],
    query_terms: List[str],
) -> Set[str]:
    valid_terms = [q for q in query_terms if len(q) >= 3]
    if not valid_terms:
        return set()
    fts_query = " OR ".join(f'"{q}"' for q in valid_terms)
    try:
        cursor.execute("SELECT id FROM fts_working WHERE fts_working MATCH ? LIMIT 15", (fts_query,))
        return {row[0] for row in cursor.fetchall() if row[0] in nodes}
    except sqlite3.Error:
        return set()


def _ppr_step(
    v: Dict[str, float],
    trans: Dict[str, Dict[str, float]],
    p: Dict[str, float],
    alpha: float,
) -> Dict[str, float]:
    next_v: Dict[str, float] = defaultdict(float)
    for u, rank in v.items():
        if rank <= 0.0:
            continue
        targets = trans.get(u) or p
        for nxt, prob in targets.items():
            next_v[nxt] += alpha * rank * prob
    for node, tele_prob in p.items():
        next_v[node] += (1.0 - alpha) * tele_prob
    return next_v


def _run_power_iteration(
    nodes: Set[str],
    seed_nodes: Set[str],
    trans: Dict[str, Dict[str, float]],
    alpha: float,
    max_iter: int,
) -> Dict[str, float]:
    inv_seeds = 1.0 / len(seed_nodes)
    p = {node: (inv_seeds if node in seed_nodes else 0.0) for node in nodes}
    v = dict(p)
    for _ in range(max_iter):
        next_v = _ppr_step(v, trans, p, alpha)
        diff = sum(abs(next_v[n] - v[n]) for n in nodes)
        v = next_v
        if diff < 1e-5:
            break
    return v


def _hydrate_node(cursor: sqlite3.Cursor, node_id: str, score: float) -> Dict[str, Any]:
    cursor.execute(
        "SELECT content, source, veracity, valid_until FROM working_memory WHERE id = ?",
        (node_id,),
    )
    wm_row = cursor.fetchone()
    if wm_row:
        return {
            "type": "memory",
            "id": node_id,
            "score": round(score, 5),
            "content": wm_row[0],
            "source": wm_row[1],
            "veracity": wm_row[2],
            "valid_until": wm_row[3],
        }

    cursor.execute(
        "SELECT subject, predicate, object, confidence FROM consolidated_facts WHERE id = ?",
        (node_id,),
    )
    cf_row = cursor.fetchone()
    if cf_row:
        return {
            "type": "fact",
            "id": node_id,
            "score": round(score, 5),
            "fact": f"{cf_row[0]} -> {cf_row[1]} -> {cf_row[2]}",
            "confidence": cf_row[3],
        }

    return {"type": "entity", "id": node_id, "score": round(score, 5), "label": node_id}


def run_associative_ppr(
    query_terms: List[str],
    top_k: int = 10,
    alpha: float = 0.85,
    max_iter: int = 20,
    db_path: str = "",
) -> Dict[str, Any]:
    """Runs Personalized PageRank over Mnemosyne graph nodes seeded with query terms."""
    resolved_db = db_path or resolve_db_path()
    conn = sqlite3.connect(f"file:{resolved_db}?mode=ro", uri=True)
    try:
        cursor = conn.cursor()
        t0 = time.perf_counter()
        adj, nodes = _load_graph(cursor)
        trans = _build_transitions(adj)
        seed_nodes = _find_seed_nodes(cursor, nodes, query_terms)
        if not seed_nodes:
            return {
                "status": "no_seeds_found",
                "query": query_terms,
                "latency_ms": (time.perf_counter() - t0) * 1000,
                "results": [],
            }
        scores = _run_power_iteration(nodes, seed_nodes, trans, alpha, max_iter)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        ranked = sorted(
            ((n, s) for n, s in scores.items() if n not in seed_nodes),
            key=lambda item: item[1],
            reverse=True,
        )[:top_k]
        results = [_hydrate_node(cursor, node_id, score) for node_id, score in ranked]
    finally:
        conn.close()

    return {
        "status": "ok",
        "query": query_terms,
        "seed_nodes": list(seed_nodes)[:10],
        "latency_ms": round(elapsed_ms, 2),
        "total_nodes_traversed": len(nodes),
        "results": results,
    }


def _print_table(output: Dict[str, Any]) -> None:
    print(f"\nHippoRAG Associative Recall for: {', '.join(output['query'])}")
    print(f"Latency: {output['latency_ms']}ms | Traversed Nodes: {output.get('total_nodes_traversed', 0)}")
    print(f"Seed Entities ({len(output.get('seed_nodes', []))}): {', '.join(output.get('seed_nodes', []))}\n")
    print(f"{'RANK':4} {'SCORE':8} {'TYPE':8} {'CONTENT / FACT'}")
    print("-" * 80)
    for idx, row in enumerate(output.get("results", []), 1):
        desc = row.get("content") or row.get("fact") or row.get("label", "")
        print(f"{idx:<4} {row['score']:<8.4f} {row['type']:<8} {desc.replace(chr(10), ' ')[:65]}")
    print()


def main() -> None:
    parser = argparse.ArgumentParser(description="HippoRAG-Style Associative Memory Recall via Personalized PageRank")
    parser.add_argument("terms", nargs="+", help="Query keywords or entity names")
    parser.add_argument("--top-k", type=int, default=10, help="Max results to return (default: 10)")
    parser.add_argument("--alpha", type=float, default=0.85, help="Teleport probability parameter (default: 0.85)")
    parser.add_argument("--max-iter", type=int, default=20, help="Power iteration steps (default: 20)")
    parser.add_argument("--db-path", default="", help="Explicit path to mnemosyne.db")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output raw JSON results")
    args = parser.parse_args()

    try:
        output = run_associative_ppr(
            query_terms=args.terms,
            top_k=args.top_k,
            alpha=args.alpha,
            max_iter=args.max_iter,
            db_path=args.db_path,
        )
    except Exception as exc:
        sys.stderr.write(f"ERROR: Associative recall failed: {exc}\n")
        sys.exit(1)

    if args.as_json:
        print(json.dumps(output, indent=2))
        return
    _print_table(output)


if __name__ == "__main__":
    main()
