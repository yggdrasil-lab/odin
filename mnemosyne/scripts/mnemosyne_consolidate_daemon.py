#!/usr/bin/env python3
"""mnemosyne_consolidate_daemon.py - Autonomous Memory Consolidation & Dreaming Daemon for Mnemosyne.

Standalone dreaming and maintenance pipeline:
1. Tracks dreamed working memories in `dreaming_processed` so `working_memory.consolidated_at`
   remains strictly owned by Mnemosyne's episodic consolidation and vector indexing pipeline.
2. Calls the configured OpenAI-compatible LLM endpoint (`MNEMOSYNE_LLM_BASE_URL`,
   `MNEMOSYNE_LLM_API_KEY`, `MNEMOSYNE_LLM_MODEL`) to extract structured entity triples.
3. Upserts extracted facts into `consolidated_facts` and bidirectional `graph_edges`.
4. Executes temporal hygiene repairs via `mnemosyne_temporal_hygiene` (even on 0-item runs).
5. Supports idempotent `--repair-vectors` to seed `dreaming_processed`, clear orphaned
   `working_memory.consolidated_at` stamps, and rebuild vector indexes via `reindex_vectors()`.
6. Supports `--notify-discord` using `DISCORD_BOT_TOKEN` + `DISCORD_CHANNEL_INFO_ID` with a custom bot User-Agent.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Set, Tuple
import urllib.error
import urllib.request

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

try:
    from mnemosyne_temporal_hygiene import audit_temporal_hygiene
except ImportError:
    audit_temporal_hygiene = None

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] [dreaming-daemon] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("dreaming-daemon")

DISCORD_USER_AGENT = "Yggdrasil-Mnemosyne/1.0 (DiscordBot)"
DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_MAX_CONTENT_CHARS = 2000
DISCORD_TIMEOUT_SECONDS = 15
DISCORD_FORUM_CHANNEL_TYPES = frozenset({15, 16})
DISCORD_THREAD_TITLE_MAX_CHARS = 100
DISCORD_ERROR_BODY_MAX_CHARS = 500
SQL_CHUNK_SIZE = 500
DEFAULT_REINDEX_BATCH_SIZE = 64

NOISE_SUBJECTS = frozenset([
    "this", "that", "it", "everything", "something", "anything",
    "what", "here", "there", "none", "i", "we", "you", "they",
    "he", "she", "someone", "anyone", "nothing", "all",
])

DREAMING_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS dreaming_processed (
    memory_id TEXT PRIMARY KEY,
    dreamed_at TEXT NOT NULL
)
"""


def resolve_db_path(explicit_path: Optional[str] = None) -> str:
    """Resolves Mnemosyne SQLite DB path dynamically for container and host runtimes."""
    if explicit_path and os.path.isfile(explicit_path):
        return explicit_path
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


def is_llm_enabled() -> bool:
    """Returns whether LLM triple extraction is enabled via MNEMOSYNE_LLM_ENABLED."""
    raw = os.environ.get("MNEMOSYNE_LLM_ENABLED", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def generate_fact_id(subject: str, predicate: str, obj: str) -> str:
    """Generates a deterministic fact ID based on normalized triple values."""
    norm = f"{subject.strip().lower()}:{predicate.strip().lower()}:{obj.strip().lower()}"
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:24]
    return f"cf_{digest}"


def ensure_dreaming_table(conn: sqlite3.Connection) -> None:
    """Creates the dreaming_processed tracking table if it does not already exist."""
    conn.execute(DREAMING_TABLE_DDL)
    conn.commit()


def _resolve_completions_url(base_url: str) -> str:
    """Normalizes an OpenAI-compatible base URL into a chat completions endpoint."""
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/chat/completions"):
        return cleaned
    return f"{cleaned}/chat/completions"


class LLMCaller:
    """Fail-loud OpenAI-compatible HTTP client for dreaming triple extraction."""

    def __init__(self, timeout: int = 120) -> None:
        self.timeout = timeout
        self.api_key = os.environ.get("MNEMOSYNE_LLM_API_KEY", "").strip()
        self.base_url = os.environ.get("MNEMOSYNE_LLM_BASE_URL", "").strip()
        self.model = os.environ.get("MNEMOSYNE_LLM_MODEL", "").strip()
        self._validate_config()
        self.endpoint = _resolve_completions_url(self.base_url)

    def _validate_config(self) -> None:
        missing = []
        if not self.api_key:
            missing.append("MNEMOSYNE_LLM_API_KEY")
        if not self.base_url:
            missing.append("MNEMOSYNE_LLM_BASE_URL")
        if not self.model:
            missing.append("MNEMOSYNE_LLM_MODEL")
        if missing:
            raise RuntimeError(
                f"LLM extraction is enabled but missing required environment variable(s): {', '.join(missing)}"
            )

    def complete(self, prompt: str, max_tokens: int = 4096, temperature: float = 0.1, reasoning_effort: str = "low") -> str:
        """Calls the configured chat completions endpoint and returns assistant text."""
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You are a memory consolidation engine. Extract structured knowledge triples. "
                        "Output strict JSON format only."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "reasoning_effort": reasoning_effort,
        }
        req = urllib.request.Request(
            self.endpoint,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.api_key}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise RuntimeError(f"LLM endpoint returned missing choices (model={data.get('model')}).")
        choice = choices[0]
        content = (choice.get("message") or {}).get("content")
        if not isinstance(content, str) or not content.strip():
            usage = data.get("usage") or {}
            details = usage.get("completion_tokens_details") or {}
            reasoning_tokens = details.get("reasoning_tokens")
            raise RuntimeError(
                "LLM endpoint returned empty or non-string content "
                f"(model={data.get('model')}, finish_reason={choice.get('finish_reason')}, "
                f"reasoning_tokens={reasoning_tokens})."
            )
        return content.strip()


def clean_llm_json_response(raw_text: str) -> List[Dict[str, Any]]:
    """Cleans code fences and parses JSON array of extracted triples."""
    if not raw_text or not raw_text.strip():
        return []

    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text).strip()

    start = text.find("[")
    end = text.rfind("]")
    if start != -1 and end != -1 and end > start:
        text = text[start : end + 1]

    try:
        data = json.loads(text)
        if isinstance(data, list):
            return data
    except json.JSONDecodeError as exc:
        logger.debug("Failed parsing JSON directly: %s. Attempting regex extraction.", exc)

    pattern = re.compile(
        r'\{[^{}]*"subject"\s*:\s*"([^"]+)"[^{}]*"predicate"\s*:\s*"([^"]+)"[^{}]*"object"\s*:\s*"([^"]+)"[^{}]*\}'
    )
    return [
        {"subject": subj, "predicate": pred, "object": obj, "confidence": 0.8}
        for subj, pred, obj in pattern.findall(raw_text)
    ]


def filter_valid_triple(triple: Dict[str, Any]) -> Optional[Tuple[str, str, str, float, str]]:
    """Validates triple structure and applies anti-noise filters."""
    subj = str(triple.get("subject") or "").strip()
    pred = str(triple.get("predicate") or "").strip()
    obj = str(triple.get("object") or "").strip()
    mem_id = str(triple.get("memory_id") or "").strip()

    if not subj or not pred or not obj:
        return None
    if subj.lower() in NOISE_SUBJECTS or obj.lower() in NOISE_SUBJECTS:
        return None
    if subj.lower() == obj.lower():
        return None
    if len(subj) > 120 or len(pred) > 60 or len(obj) > 200:
        return None
    if len(subj) < 2 or len(pred) < 2 or len(obj) < 2:
        return None

    try:
        conf = max(0.1, min(1.0, float(triple.get("confidence", 0.75))))
    except (TypeError, ValueError):
        conf = 0.75

    return (subj, pred, obj, conf, mem_id)


def build_extraction_prompt(chunk: List[Tuple[str, str]]) -> str:
    """Builds a structured prompt instructing the LLM to extract durable knowledge triples."""
    memories_text = [
        f"- ID: {mem_id}\n  Content: {content.replace(chr(10), ' ').strip()}"
        for mem_id, content in chunk
    ]
    return (
        "You are an autonomous memory consolidation engine (Dreaming Daemon).\n"
        "Your task is to extract atomic, durable knowledge triples (subject, predicate, object) from the working memories below.\n\n"
        "EXTRACTION RULES:\n"
        "1. Focus strictly on durable facts, architectural decisions, preferences, versions, configurations, and relationships.\n"
        "2. Do NOT extract ephemeral conversational noise, greeting pleasantries, or temporary status (e.g. 'working', 'done').\n"
        "3. Subjects MUST be specific entities (names, services, libraries, repositories, files, protocols). NEVER use pronouns or generic words ('it', 'this', 'that', 'everything', 'something', 'none').\n"
        "4. Predicates MUST be concise relationship verbs (e.g. 'uses', 'depends_on', 'deployed_to', 'prefers', 'configured_as', 'version', 'manages', 'author_of').\n"
        "5. Assign a confidence score from 0.5 to 1.0 based on how explicitly the fact is stated.\n"
        "6. Output MUST be a valid JSON array of objects with keys: 'memory_id', 'subject', 'predicate', 'object', 'confidence'.\n\n"
        "INPUT MEMORIES:\n"
        f"{chr(10).join(memories_text)}\n\n"
        "RESPONSE (strict JSON array only):"
    )


def fetch_undreamed_memories(cursor: sqlite3.Cursor, limit: int) -> List[Tuple[str, str, str]]:
    """Fetches working memories not yet recorded in dreaming_processed."""
    cursor.execute(
        """
        SELECT wm.id, wm.content, wm.timestamp
        FROM working_memory wm
        LEFT JOIN dreaming_processed dp ON dp.memory_id = wm.id
        WHERE dp.memory_id IS NULL
        ORDER BY wm.timestamp ASC
        LIMIT ?
        """,
        (limit,),
    )
    return cursor.fetchall()


def mark_memories_dreamed(cursor: sqlite3.Cursor, memory_ids: List[str], dreamed_at: str) -> None:
    """Records processed memory IDs in dreaming_processed without touching working_memory."""
    for start in range(0, len(memory_ids), SQL_CHUNK_SIZE):
        batch = [(mem_id, dreamed_at) for mem_id in memory_ids[start : start + SQL_CHUNK_SIZE]]
        cursor.executemany(
            "INSERT OR IGNORE INTO dreaming_processed (memory_id, dreamed_at) VALUES (?, ?)",
            batch,
        )


def _insert_consolidated_fact(
    cursor: sqlite3.Cursor,
    fact_id: str,
    triple: Tuple[str, str, str, float, str],
    now_iso: str,
) -> None:
    subj, pred, obj, conf, source_id = triple
    cursor.execute(
        """
        INSERT INTO consolidated_facts (
            id, subject, predicate, object, confidence,
            mention_count, first_seen, last_seen, sources_json,
            veracity, superseded_by, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, 'stated', NULL, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
        """,
        (fact_id, subj, pred, obj, conf, now_iso, now_iso, json.dumps([source_id])),
    )


def upsert_consolidated_fact(
    cursor: sqlite3.Cursor,
    fact_id: str,
    triple: Tuple[str, str, str, float, str],
    now_iso: str,
) -> bool:
    """Upserts a fact row into consolidated_facts. Returns True if created, False if updated."""
    subj, pred, obj, conf, source_id = triple
    cursor.execute(
        """
        SELECT id, confidence, mention_count, sources_json
        FROM consolidated_facts
        WHERE id = ? OR (LOWER(subject) = LOWER(?) AND LOWER(predicate) = LOWER(?) AND LOWER(object) = LOWER(?))
        """,
        (fact_id, subj, pred, obj),
    )
    existing = cursor.fetchone()
    if not existing:
        _insert_consolidated_fact(cursor, fact_id, triple, now_iso)
        return True

    ext_id, ext_conf, ext_count, ext_sources = existing
    sources_list = _parse_sources_list(ext_sources)
    if source_id not in sources_list:
        sources_list.append(source_id)
    cursor.execute(
        """
        UPDATE consolidated_facts
        SET confidence = ?, mention_count = ?, last_seen = ?,
            sources_json = ?, updated_at = CURRENT_TIMESTAMP
        WHERE id = ?
        """,
        (max(float(ext_conf or 0.5), conf), (ext_count or 1) + 1, now_iso, json.dumps(sources_list), ext_id),
    )
    return False


def _parse_sources_list(raw_sources: Optional[str]) -> List[str]:
    if not raw_sources:
        return []
    try:
        parsed = json.loads(raw_sources)
        return parsed if isinstance(parsed, list) else []
    except json.JSONDecodeError:
        return []


def upsert_graph_edge(
    cursor: sqlite3.Cursor,
    source: str,
    target: str,
    edge_type: str,
    weight: float,
    now_iso: str,
    *,
    update_existing: bool = True,
) -> Tuple[int, int]:
    """Inserts or updates a single graph_edges row. Returns (created, updated)."""
    cursor.execute(
        "SELECT id FROM graph_edges WHERE source = ? AND target = ? AND edge_type = ?",
        (source, target, edge_type),
    )
    existing = cursor.fetchone()
    if existing:
        if update_existing:
            cursor.execute(
                "UPDATE graph_edges SET weight = MAX(weight, ?), timestamp = ? WHERE id = ?",
                (weight, now_iso, existing[0]),
            )
            return (0, 1)
        return (0, 0)

    cursor.execute(
        """
        INSERT INTO graph_edges (source, target, edge_type, weight, timestamp, created_at)
        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """,
        (source, target, edge_type, weight, now_iso),
    )
    return (1, 0)


def persist_triple(
    cursor: sqlite3.Cursor,
    triple: Tuple[str, str, str, float, str],
    chunk_ids: List[str],
    now_iso: str,
) -> Tuple[int, int, int, int]:
    """Persists one validated triple and its bidirectional and provenance edges."""
    subj, pred, obj, conf, mem_id = triple
    source_id = mem_id if mem_id in chunk_ids else chunk_ids[0]
    fact_id = generate_fact_id(subj, pred, obj)

    created_fact = upsert_consolidated_fact(cursor, fact_id, (subj, pred, obj, conf, source_id), now_iso)
    inv_pred = pred[4:] if pred.startswith("inv_") else f"inv_{pred}"

    c_a, u_a = upsert_graph_edge(cursor, subj, obj, pred, conf, now_iso)
    c_b, u_b = upsert_graph_edge(cursor, obj, subj, inv_pred, conf, now_iso)
    c_c, u_c = upsert_graph_edge(
        cursor, f"mem_{source_id}", subj, "mentions", conf, now_iso, update_existing=False
    )
    return (1 if created_fact else 0, 0 if created_fact else 1, c_a + c_b + c_c, u_a + u_b + u_c)


def run_temporal_hygiene(resolved_db: str, repair: bool) -> Optional[Dict[str, Any]]:
    """Runs temporal hygiene audit/repair without failing the overall dreaming run."""
    try:
        if audit_temporal_hygiene:
            return audit_temporal_hygiene(db_path=resolved_db, repair=repair)
        cmd = ["mnemosyne-hygiene-audit", "--db-path", resolved_db, "--json"]
        if repair:
            cmd.insert(1, "--repair")
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if res.returncode == 0:
            return json.loads(res.stdout)
    except Exception as exc:
        logger.warning("Temporal hygiene audit step failed non-fatally: %s", exc)
    return None


def _build_consolidation_report(
    resolved_db: str,
    dry_run: bool,
    counts: Dict[str, int],
    hygiene_report: Optional[Dict[str, Any]],
    t0: float,
) -> Dict[str, Any]:
    return {
        "status": "ok",
        "database": resolved_db,
        "mode": "dry_run" if dry_run else "commit",
        "items_processed": counts["items_processed"],
        "triples_extracted": counts["triples_extracted"],
        "facts_created": counts["facts_created"],
        "facts_updated": counts["facts_updated"],
        "edges_created": counts["edges_created"],
        "edges_updated": counts["edges_updated"],
        "hygiene_report": hygiene_report,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def _extract_chunk_triples(
    llm: LLMCaller,
    chunk: List[Tuple[str, str, str]],
) -> List[Tuple[str, str, str, float, str]]:
    chunk_items = [(row[0], row[1]) for row in chunk]
    chunk_ids = [row[0] for row in chunk]
    raw_triples = clean_llm_json_response(llm.complete(build_extraction_prompt(chunk_items)))
    valid: List[Tuple[str, str, str, float, str]] = []
    for item in raw_triples:
        if not item.get("memory_id") and len(chunk_ids) == 1:
            item["memory_id"] = chunk_ids[0]
        filtered = filter_valid_triple(item)
        if filtered:
            valid.append(filtered)
    return valid


def _persist_chunk_triples(
    cursor: sqlite3.Cursor,
    valid_triples: List[Tuple[str, str, str, float, str]],
    chunk_ids: List[str],
    now_iso: str,
    counts: Dict[str, int],
) -> None:
    for triple in valid_triples:
        fc, fu, ec, eu = persist_triple(cursor, triple, chunk_ids, now_iso)
        counts["facts_created"] += fc
        counts["facts_updated"] += fu
        counts["edges_created"] += ec
        counts["edges_updated"] += eu


def _process_consolidation_chunks(
    cursor: sqlite3.Cursor,
    llm: LLMCaller,
    undreamed_rows: List[Tuple[str, str, str]],
    chunk_size: int,
    dry_run: bool,
    now_iso: str,
    counts: Dict[str, int],
) -> List[str]:
    processed_ids: List[str] = []
    for i in range(0, len(undreamed_rows), chunk_size):
        chunk = undreamed_rows[i : i + chunk_size]
        chunk_ids = [row[0] for row in chunk]
        valid_triples = _extract_chunk_triples(llm, chunk)
        counts["triples_extracted"] += len(valid_triples)
        logger.info(
            "Chunk %d-%d: extracted %d valid triples from %d memories",
            i + 1,
            min(i + chunk_size, len(undreamed_rows)),
            len(valid_triples),
            len(chunk),
        )
        if not dry_run:
            _persist_chunk_triples(cursor, valid_triples, chunk_ids, now_iso, counts)
        processed_ids.extend(chunk_ids)
    return processed_ids


def _empty_counts() -> Dict[str, int]:
    return {
        "items_processed": 0,
        "triples_extracted": 0,
        "facts_created": 0,
        "facts_updated": 0,
        "edges_created": 0,
        "edges_updated": 0,
    }


def consolidate_memory_batch(
    db_path: Optional[str] = None,
    batch_size: int = 50,
    chunk_size: int = 5,
    dry_run: bool = False,
    max_items: Optional[int] = None,
    timeout: int = 120,
) -> Dict[str, Any]:
    """Runs the autonomous memory consolidation pipeline using dreaming_processed."""
    t0 = time.perf_counter()
    resolved_db = resolve_db_path(db_path)
    logger.info("Opening Mnemosyne database: %s", resolved_db)

    conn = sqlite3.connect(resolved_db, timeout=15.0)
    ensure_dreaming_table(conn)
    cursor = conn.cursor()
    effective_limit = min(batch_size, max_items) if max_items else batch_size
    undreamed_rows = fetch_undreamed_memories(cursor, effective_limit)
    counts = _empty_counts()

    if not undreamed_rows or not is_llm_enabled():
        conn.close()
        reason = "No un-dreamed working memories found." if not undreamed_rows else "LLM extraction disabled via MNEMOSYNE_LLM_ENABLED."
        logger.info("%s Running temporal hygiene only.", reason)
        return _build_consolidation_report(resolved_db, dry_run, counts, run_temporal_hygiene(resolved_db, repair=not dry_run), t0)

    logger.info("Found %d un-dreamed memories (batch limit: %d)", len(undreamed_rows), effective_limit)
    llm = LLMCaller(timeout=timeout)
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        processed_ids = _process_consolidation_chunks(cursor, llm, undreamed_rows, chunk_size, dry_run, now_iso, counts)
        counts["items_processed"] = len(processed_ids)
        if not dry_run and processed_ids:
            mark_memories_dreamed(cursor, processed_ids, now_iso)
            conn.commit()
            logger.info("Recorded %d memory IDs in dreaming_processed", len(processed_ids))
    finally:
        conn.close()

    hygiene = run_temporal_hygiene(resolved_db, repair=not dry_run) if not dry_run else None
    if hygiene:
        logger.info(
            "Temporal hygiene completed: %d expired closed, %d clashes resolved, %d bad edges removed",
            hygiene["expired_active_memories"]["repaired"],
            hygiene["contradiction_clashes"]["repaired"],
            hygiene["invalid_edges"]["repaired"],
        )
    return _build_consolidation_report(resolved_db, dry_run, counts, hygiene, t0)


def load_episodic_source_ids(cursor: sqlite3.Cursor) -> Set[str]:
    """Returns working_memory IDs referenced by episodic_memory.summary_of."""
    cursor.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'episodic_memory'")
    if cursor.fetchone() is None:
        raise RuntimeError("Missing required episodic_memory table; refusing to clear consolidated_at.")
    cursor.execute(
        "SELECT summary_of FROM episodic_memory WHERE summary_of IS NOT NULL AND summary_of != ''"
    )
    refs: Set[str] = set()
    for (summary_of,) in cursor.fetchall():
        for part in str(summary_of).split(","):
            cleaned = part.strip()
            if cleaned:
                refs.add(cleaned)
    return refs


def seed_dreaming_processed(cursor: sqlite3.Cursor, *, dry_run: bool = False) -> int:
    """Seeds dreaming_processed from working_memory rows carrying consolidated_at."""
    if dry_run:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM working_memory wm
            LEFT JOIN dreaming_processed dp ON dp.memory_id = wm.id
            WHERE wm.consolidated_at IS NOT NULL AND dp.memory_id IS NULL
            """
        )
        return int(cursor.fetchone()[0])

    cursor.execute(
        """
        INSERT OR IGNORE INTO dreaming_processed (memory_id, dreamed_at)
        SELECT id, consolidated_at
        FROM working_memory
        WHERE consolidated_at IS NOT NULL
        """
    )
    return int(cursor.rowcount)


def clear_unmigrated_consolidated_at(
    cursor: sqlite3.Cursor,
    episodic_refs: Set[str],
    *,
    dry_run: bool = False,
) -> int:
    """Resets consolidated_at to NULL for rows not linked from episodic_memory.summary_of."""
    cursor.execute("SELECT id FROM working_memory WHERE consolidated_at IS NOT NULL")
    to_clear = [row[0] for row in cursor.fetchall() if row[0] not in episodic_refs]
    if dry_run or not to_clear:
        return len(to_clear)

    for start in range(0, len(to_clear), SQL_CHUNK_SIZE):
        chunk = to_clear[start : start + SQL_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        cursor.execute(
            f"UPDATE working_memory SET consolidated_at = NULL WHERE id IN ({placeholders})",
            chunk,
        )
    return len(to_clear)


def run_vector_reindex(resolved_db: str, *, dry_run: bool = False) -> Dict[str, Any]:
    """Rebuilds Mnemosyne vector indexes via BeamMemory and reindex_vectors."""
    from mnemosyne.core.beam import BeamMemory, reindex_vectors as beam_reindex_vectors

    beam = BeamMemory(db_path=resolved_db)
    try:
        return beam_reindex_vectors(beam.conn, batch_size=DEFAULT_REINDEX_BATCH_SIZE, dry_run=dry_run)
    finally:
        beam.conn.close()


def repair_vectors(db_path: Optional[str] = None, *, dry_run: bool = False) -> Dict[str, Any]:
    """Idempotently repairs dreaming_processed, orphaned consolidated_at stamps, and vector indexes."""
    t0 = time.perf_counter()
    resolved_db = resolve_db_path(db_path)
    conn = sqlite3.connect(resolved_db, timeout=15.0)
    try:
        ensure_dreaming_table(conn)
        cursor = conn.cursor()
        seeded = seed_dreaming_processed(cursor, dry_run=dry_run)
        episodic_refs = load_episodic_source_ids(cursor)
        cleared = clear_unmigrated_consolidated_at(cursor, episodic_refs, dry_run=dry_run)
        if not dry_run:
            conn.commit()
    finally:
        conn.close()

    reindex_result = run_vector_reindex(resolved_db, dry_run=dry_run)
    wm_reindexed = int(reindex_result.get("working_memory_reindexed", 0))
    ep_reindexed = int(reindex_result.get("episodic_memory_reindexed", 0))

    return {
        "status": "ok",
        "database": resolved_db,
        "mode": "repair_vectors_dry_run" if dry_run else "repair_vectors",
        "seeded_dreaming_processed": seeded,
        "cleared_consolidated_at": cleared,
        "working_memory_reindexed": wm_reindexed,
        "episodic_memory_reindexed": ep_reindexed,
        "reindexed_vectors": wm_reindexed + ep_reindexed,
        "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def require_discord_bot_config(
    explicit_token: Optional[str] = None,
    explicit_channel_id: Optional[str] = None,
) -> Tuple[str, str]:
    """Returns (bot_token, channel_id) or raises loudly if either is missing."""
    token = (explicit_token if explicit_token is not None else os.environ.get("DISCORD_BOT_TOKEN", "")).strip()
    channel_id = (
        explicit_channel_id if explicit_channel_id is not None else os.environ.get("DISCORD_CHANNEL_INFO_ID", "")
    ).strip()
    missing = []
    if not token:
        missing.append("DISCORD_BOT_TOKEN")
    if not channel_id:
        missing.append("DISCORD_CHANNEL_INFO_ID")
    if missing:
        raise RuntimeError(f"Missing required Discord configuration for --notify-discord: {', '.join(missing)}")
    return token, channel_id


def bound_discord_content(content: str, max_chars: int = DISCORD_MAX_CONTENT_CHARS) -> str:
    """Bounds Discord message content to the API character ceiling."""
    if len(content) <= max_chars:
        return content
    return f"{content[: max_chars - 3]}..."


def format_discord_summary(report: Dict[str, Any]) -> str:
    """Formats a concise Markdown summary for Discord delivery."""
    if report.get("mode", "").startswith("repair_vectors"):
        return bound_discord_content(
            "**Mnemosyne Vector Repair**\n"
            f"- Mode: `{report['mode']}`\n"
            f"- Seeded `dreaming_processed`: **{report['seeded_dreaming_processed']}**\n"
            f"- Cleared `consolidated_at`: **{report['cleared_consolidated_at']}**\n"
            f"- Reindexed vectors: **{report['reindexed_vectors']}** "
            f"(wm={report['working_memory_reindexed']}, ep={report['episodic_memory_reindexed']})\n"
            f"- Latency: `{report['latency_ms']}ms`"
        )

    hygiene = report.get("hygiene_report") or {}
    exp = hygiene.get("expired_active_memories", {}).get("repaired", 0)
    clash = hygiene.get("contradiction_clashes", {}).get("repaired", 0)
    edges = hygiene.get("invalid_edges", {}).get("repaired", 0)
    return bound_discord_content(
        "**Mnemosyne Dreaming Consolidation**\n"
        f"- Mode: `{report['mode']}` | Processed: **{report['items_processed']}**\n"
        f"- Triples: **{report['triples_extracted']}** | "
        f"Facts: +{report['facts_created']} / ~{report['facts_updated']} | "
        f"Edges: +{report['edges_created']} / ~{report['edges_updated']}\n"
        f"- Hygiene: expired={exp}, clashes={clash}, bad_edges={edges}\n"
        f"- Latency: `{report['latency_ms']}ms`"
    )


def _read_http_error_body(exc: urllib.error.HTTPError) -> str:
    """Safely extracts and truncates an HTTP error response body for diagnostics."""
    try:
        raw = exc.read()
    except Exception:
        return ""
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    if len(text) > DISCORD_ERROR_BODY_MAX_CHARS:
        return f"{text[: DISCORD_ERROR_BODY_MAX_CHARS - 3]}..."
    return text


def _discord_request(
    url: str,
    token: str,
    payload: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Executes a Discord Bot REST API request and fails loudly with HTTP error bodies."""
    method = "POST" if payload is not None else "GET"
    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": DISCORD_USER_AGENT,
    }
    data: Optional[bytes] = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=DISCORD_TIMEOUT_SECONDS) as resp:
            status = getattr(resp, "status", 200)
            if status >= 400:
                raise RuntimeError(f"Discord API {method} {url} returned HTTP {status}.")
            raw_body = resp.read()
    except urllib.error.HTTPError as exc:
        err_body = _read_http_error_body(exc)
        detail = f": {err_body}" if err_body else ""
        raise RuntimeError(f"Discord API {method} {url} returned HTTP {exc.code}{detail}") from exc

    if not raw_body:
        return {}
    parsed = json.loads(raw_body.decode("utf-8"))
    return parsed if isinstance(parsed, dict) else {}


def _build_discord_thread_title(report: Dict[str, Any]) -> str:
    """Builds a <=100-char forum thread title for Discord forum/media channels."""
    today = datetime.now().strftime("%Y-%m-%d")
    prefix = "Mnemosyne Repair" if report.get("mode", "").startswith("repair_vectors") else "Mnemosyne Dreaming"
    return f"{prefix} - {today}"[:DISCORD_THREAD_TITLE_MAX_CHARS]


def send_discord_notification(
    report: Dict[str, Any],
    bot_token: Optional[str] = None,
    channel_id: Optional[str] = None,
) -> None:
    """Posts a concise Markdown summary to a Discord text or forum channel via Bot REST API."""
    token, target_channel = require_discord_bot_config(bot_token, channel_id)
    content = bound_discord_content(format_discord_summary(report))
    channel_info = _discord_request(f"{DISCORD_API_BASE}/channels/{target_channel}", token)
    if channel_info.get("type") in DISCORD_FORUM_CHANNEL_TYPES:
        target_url = f"{DISCORD_API_BASE}/channels/{target_channel}/threads"
        payload: Dict[str, Any] = {
            "name": _build_discord_thread_title(report),
            "message": {"content": content},
        }
    else:
        target_url = f"{DISCORD_API_BASE}/channels/{target_channel}/messages"
        payload = {"content": content}
    _discord_request(target_url, token, payload=payload)


def print_human_report(report: Dict[str, Any]) -> None:
    """Prints a readable console summary for either consolidation or vector repair."""
    if report.get("mode", "").startswith("repair_vectors"):
        print("\n" + "=" * 65)
        print("Mnemosyne Vector & Consolidation Ownership Repair")
        print("=" * 65)
        print(f"Database:                   {report['database']}")
        print(f"Mode:                       {report['mode'].upper()}")
        print(f"Seeded dreaming_processed:  {report['seeded_dreaming_processed']}")
        print(f"Cleared consolidated_at:    {report['cleared_consolidated_at']}")
        print(f"Reindexed vectors:          {report['reindexed_vectors']}")
        print(f"Latency:                    {report['latency_ms']}ms")
        print("=" * 65 + "\n")
        return

    print("\n" + "=" * 65)
    print("Mnemosyne Autonomous Memory Consolidation ('Dreaming' Daemon)")
    print("=" * 65)
    print(f"Database:         {report['database']}")
    print(f"Mode:             {report['mode'].upper()}")
    print(f"Memories Batched: {report['items_processed']}")
    print(f"Triples Extracted:{report['triples_extracted']}")
    print(f"Facts Created:    {report['facts_created']} (Updated: {report['facts_updated']})")
    print(f"Edges Created:    {report['edges_created']} (Updated: {report['edges_updated']})")
    print(f"Latency:          {report['latency_ms']}ms")

    hygiene = report.get("hygiene_report")
    if hygiene:
        print("-" * 65)
        print("Temporal Hygiene & Contradiction Resolution:")
        print(f"  - Expired active memories closed:  {hygiene.get('expired_active_memories', {}).get('repaired', 0)}")
        print(f"  - Contradiction clashes resolved:  {hygiene.get('contradiction_clashes', {}).get('repaired', 0)}")
        print(f"  - Invalid graph edges removed:     {hygiene.get('invalid_edges', {}).get('repaired', 0)}")
    print("=" * 65 + "\n")


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Autonomous Memory Consolidation & Dreaming Daemon for Mnemosyne")
    parser.add_argument("--batch-size", type=int, default=50, help="Number of memories to process per run (default: 50)")
    parser.add_argument("--chunk-size", type=int, default=5, help="Number of memories per LLM extraction call (default: 5)")
    parser.add_argument("--dry-run", action="store_true", help="Preview consolidation or repair without persisting changes")
    parser.add_argument("--db-path", default="", help="Explicit path to mnemosyne.db")
    parser.add_argument("--max-items", type=int, default=None, help="Upper bound cap on memories to process")
    parser.add_argument("--timeout", type=int, default=120, help="LLM timeout in seconds (default: 120)")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Output raw JSON results")
    parser.add_argument(
        "--repair-vectors",
        action="store_true",
        help="Seed dreaming_processed, reset unmigrated consolidated_at stamps, and rebuild vector indexes",
    )
    parser.add_argument(
        "--notify-discord",
        action="store_true",
        help="POST concise summary via Discord Bot REST API (requires DISCORD_BOT_TOKEN and DISCORD_CHANNEL_INFO_ID)",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    try:
        discord_cfg = require_discord_bot_config() if args.notify_discord else None
        if args.repair_vectors:
            report = repair_vectors(db_path=args.db_path or None, dry_run=args.dry_run)
        else:
            report = consolidate_memory_batch(
                db_path=args.db_path or None,
                batch_size=args.batch_size,
                chunk_size=args.chunk_size,
                dry_run=args.dry_run,
                max_items=args.max_items,
                timeout=args.timeout,
            )
        if discord_cfg:
            send_discord_notification(report, bot_token=discord_cfg[0], channel_id=discord_cfg[1])
    except Exception as exc:
        sys.stderr.write(f"ERROR: Dreaming daemon failed: {exc}\n")
        return 1

    if args.as_json or args.repair_vectors:
        print(json.dumps(report, indent=2))
    else:
        print_human_report(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
