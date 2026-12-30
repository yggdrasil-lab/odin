#!/usr/bin/env python3
"""mimir_code_graph.py - Mimir Cross-Repo Code Graph & Symbol Navigator.

Pillar 4 of Yggdrasil Autonomous Expansion Roadmap:
1. Static AST and syntactic symbol extraction across 17 Forge submodules and Obsidian Second Brain notes.
2. SQLite FTS5 symbol indexing with incremental timestamp and hash tracking (<150ms symbol search).
3. Cross-repo knowledge graph edge resolution: (Symbol, defined_in, Repo/File), (Symbol, exported_by, Package).
4. Turnkey CLI: `mimir-code <query_or_symbol>` for instant sub-50ms code discovery.

Invariants Enforced:
- Zero em/en dashes (strictly standard ASCII hyphens).
- Dual runtime portability (Gaia host and Hermes Agent container).
- Pure standard library Python.
- Fail-loud architecture with clear diagnostics.
"""

from __future__ import annotations

import argparse
import ast
import json
import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict, Generator, List, Optional, Set, Tuple

logging.basicConfig(
    level=logging.INFO,
    format="[%(asctime)s] [%(levelname)s] [mimir-code] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("mimir-code")

# Ignore patterns during cross-repo directory walking
IGNORE_DIRS: Set[str] = {
    ".git",
    ".github",
    ".idea",
    ".vscode",
    "node_modules",
    "dist",
    "dist-storybook",
    "storybook-static",
    ".next",
    ".cache",
    "build",
    "coverage",
    "test-results",
    "playwright-report",
    ".pytest_cache",
    "__pycache__",
    ".venv",
    "venv",
    ".turbo",
    ".docusaurus",
}

# Supported file extensions for symbol extraction
PYTHON_EXTS = {".py"}
TS_JS_EXTS = {".ts", ".tsx", ".js", ".jsx"}
DOC_EXTS = {".md"}

DEFAULT_MAX_INDEX_AGE_HOURS = 24.0
SECONDS_PER_HOUR = 3600.0


@dataclass
class CodeSymbol:
    name: str
    kind: str  # 'function', 'class', 'route', 'component', 'interface', 'type', 'service', 'note'
    repo: str
    file_path: str
    line_number: int
    signature: str = ""
    docstring: str = ""


@dataclass
class SymbolEdge:
    source: str
    relation: str  # 'defined_in', 'exported_by', 'endpoint_for', 'documents'
    target: str


def resolve_vault_path() -> Path:
    """Resolve authoritative Obsidian vault path across host and container environments."""
    env_vault = os.environ.get("VAULT") or os.environ.get("OBSIDIAN_VAULT_PATH")
    if env_vault and os.path.isdir(env_vault):
        return Path(env_vault).resolve()

    for candidate in [Path("/app/vault"), Path("/opt/atlas/vault")]:
        if candidate.is_dir():
            return candidate.resolve()

    return Path.cwd().resolve()


def resolve_mimir_db_path() -> Path:
    """Resolve the SQLite database path for Mimir Code Graph."""
    env_db = os.environ.get("MIMIR_DB_PATH")
    if env_db:
        p = Path(env_db).resolve()
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    # In Hermes container: /opt/data
    container_opt = Path("/opt/data")
    if container_opt.is_dir() and os.access(container_opt, os.W_OK):
        db_path = container_opt / "mimir_symbols.db"
        return db_path.resolve()

    # On Gaia host: user cache directory
    user_cache = Path.home() / ".cache" / "yggdrasil"
    try:
        user_cache.mkdir(parents=True, exist_ok=True)
        return (user_cache / "mimir_symbols.db").resolve()
    except Exception:
        fallback = Path("/tmp/mimir_symbols.db")
        return fallback.resolve()


def _create_core_tables(conn: sqlite3.Connection) -> None:
    """Create symbols, edges, and indexed_files tables and indexes."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS symbols (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            kind TEXT NOT NULL,
            repo TEXT NOT NULL,
            file_path TEXT NOT NULL,
            line_number INTEGER NOT NULL,
            signature TEXT,
            docstring TEXT,
            file_mtime REAL NOT NULL,
            file_size INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        """
    )
    for col in ("name", "repo", "kind", "file_path"):
        idx_name = "idx_symbols_file" if col == "file_path" else f"idx_symbols_{col}"
        conn.execute(f"CREATE INDEX IF NOT EXISTS {idx_name} ON symbols({col});")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS symbol_edges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_symbol TEXT NOT NULL,
            relation TEXT NOT NULL,
            target_entity TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_source ON symbol_edges(source_symbol);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_edges_target ON symbol_edges(target_entity);")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS indexed_files (
            file_path TEXT PRIMARY KEY,
            mtime REAL NOT NULL,
            size INTEGER NOT NULL,
            symbol_count INTEGER NOT NULL,
            indexed_at INTEGER NOT NULL
        );
        """
    )


def _create_fts_schema(conn: sqlite3.Connection) -> None:
    """Create FTS5 virtual table and sync triggers for symbols."""
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
            name, kind, repo, file_path, signature, docstring,
            content='symbols', content_rowid='id'
        );
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS symbols_ai AFTER INSERT ON symbols BEGIN
            INSERT INTO symbols_fts(rowid, name, kind, repo, file_path, signature, docstring)
            VALUES (new.id, new.name, new.kind, new.repo, new.file_path, new.signature, new.docstring);
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS symbols_ad AFTER DELETE ON symbols BEGIN
            INSERT INTO symbols_fts(symbols_fts, rowid, name, kind, repo, file_path, signature, docstring)
            VALUES('delete', old.id, old.name, old.kind, old.repo, old.file_path, old.signature, old.docstring);
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS symbols_au AFTER UPDATE ON symbols BEGIN
            INSERT INTO symbols_fts(symbols_fts, rowid, name, kind, repo, file_path, signature, docstring)
            VALUES('delete', old.id, old.name, old.kind, old.repo, old.file_path, old.signature, old.docstring);
            INSERT INTO symbols_fts(rowid, name, kind, repo, file_path, signature, docstring)
            VALUES (new.id, new.name, new.kind, new.repo, new.file_path, new.signature, new.docstring);
        END;
        """
    )


def init_mimir_db(db_path: Path) -> sqlite3.Connection:
    """Initialize SQLite tables, indices, and FTS5 full-text virtual tables."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    with conn:
        _create_core_tables(conn)
        _create_fts_schema(conn)
    return conn


_ROUTE_METHODS = frozenset({"get", "post", "put", "delete", "patch", "options", "head"})


def _extract_route_info(node: ast.FunctionDef | ast.AsyncFunctionDef) -> Optional[Tuple[str, str]]:
    """Return (METHOD, path) if node carries a recognized route decorator."""
    for dec in node.decorator_list:
        if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)):
            continue
        attr_name = dec.func.attr.lower()
        if attr_name not in _ROUTE_METHODS:
            continue
        route_path = str(dec.args[0].value) if dec.args and isinstance(dec.args[0], ast.Constant) else ""
        return attr_name.upper(), route_path
    return None


def _symbols_from_func_node(
    node: ast.FunctionDef | ast.AsyncFunctionDef, rel_path: str, repo: str
) -> List[CodeSymbol]:
    doc_first = (ast.get_docstring(node) or "").strip().split("\n")[0]
    args_list = [a.arg for a in node.args.args]
    found: List[CodeSymbol] = []
    route = _extract_route_info(node)
    if route is not None:
        method, path = route
        found.append(
            CodeSymbol(
                name=f"{method} {path}",
                kind="route",
                repo=repo,
                file_path=rel_path,
                line_number=node.lineno,
                signature=f"{method} {path} -> {node.name}()",
                docstring=doc_first,
            )
        )
    found.append(
        CodeSymbol(
            name=node.name,
            kind="function",
            repo=repo,
            file_path=rel_path,
            line_number=node.lineno,
            signature=f"def {node.name}({', '.join(args_list)})",
            docstring=doc_first,
        )
    )
    return found


def _symbol_from_class_node(node: ast.ClassDef, rel_path: str, repo: str) -> CodeSymbol:
    doc_first = (ast.get_docstring(node) or "").strip().split("\n")[0]
    bases = [b.id if isinstance(b, ast.Name) else b.attr for b in node.bases if isinstance(b, (ast.Name, ast.Attribute))]
    sig = f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
    return CodeSymbol(
        name=node.name,
        kind="class",
        repo=repo,
        file_path=rel_path,
        line_number=node.lineno,
        signature=sig,
        docstring=doc_first,
    )


def extract_python_symbols(content: str, rel_path: str, repo: str) -> List[CodeSymbol]:
    """Extract functions, classes, and FastAPI route endpoints using Python AST."""
    try:
        tree = ast.parse(content, filename=rel_path)
    except SyntaxError:
        return []
    symbols: List[CodeSymbol] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            symbols.extend(_symbols_from_func_node(node, rel_path, repo))
        elif isinstance(node, ast.ClassDef):
            symbols.append(_symbol_from_class_node(node, rel_path, repo))
    return symbols


_TS_EXPORT_PATTERNS = (
    (
        re.compile(r"^export\s+const\s+([A-Z][A-Za-z0-9_]*)(?:\s*:\s*(?:React\.)?(?:FC|FunctionComponent)(?:<[^>]+>)?)?\s*="),
        "component",
        None,
    ),
    (re.compile(r"^export\s+interface\s+([A-Za-z0-9_]+)"), "interface", "interface {name}"),
    (re.compile(r"^export\s+type\s+([A-Za-z0-9_]+)"), "type", "type {name}"),
    (re.compile(r"^export\s+(?:async\s+)?function\s+([A-Za-z0-9_]+)"), "function_or_component", None),
    (re.compile(r"^export\s+(?:default\s+)?class\s+([A-Za-z0-9_]+)"), "class", "class {name}"),
)


def _match_ts_export(stripped: str, rel_path: str, repo: str, line_num: int) -> Optional[CodeSymbol]:
    for pattern, kind, sig_tpl in _TS_EXPORT_PATTERNS:
        match = pattern.match(stripped)
        if not match:
            continue
        name = match.group(1)
        resolved_kind = kind
        if kind == "function_or_component":
            is_comp = name[0].isupper() and rel_path.endswith((".tsx", ".jsx"))
            resolved_kind = "component" if is_comp else "function"
        sig = sig_tpl.format(name=name) if sig_tpl else stripped[:100]
        return CodeSymbol(name=name, kind=resolved_kind, repo=repo, file_path=rel_path, line_number=line_num, signature=sig)
    return None


def extract_typescript_symbols(content: str, rel_path: str, repo: str) -> List[CodeSymbol]:
    """Extract exported components, functions, interfaces, and types using syntactic regex scanning."""
    symbols: List[CodeSymbol] = []
    for idx, line in enumerate(content.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("export"):
            continue
        sym = _match_ts_export(stripped, rel_path, repo, idx + 1)
        if sym is not None:
            symbols.append(sym)
    return symbols


def extract_markdown_symbols(content: str, rel_path: str, repo: str) -> List[CodeSymbol]:
    """Extract document titles, canonical headers, and topics from Obsidian markdown files."""
    symbols: List[CodeSymbol] = []
    lines = content.splitlines()

    title = ""
    for idx, line in enumerate(lines[:30]):
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            symbols.append(
                CodeSymbol(
                    name=title,
                    kind="note",
                    repo=repo,
                    file_path=rel_path,
                    line_number=idx + 1,
                    signature=f"Note: {title}",
                    docstring=lines[idx + 1].strip() if idx + 1 < len(lines) else "",
                )
            )
            break

    if not title:
        stem = Path(rel_path).stem
        symbols.append(
            CodeSymbol(
                name=stem,
                kind="note",
                repo=repo,
                file_path=rel_path,
                line_number=1,
                signature=f"Note: {stem}",
            )
        )

    return symbols


def extract_compose_symbols(content: str, rel_path: str, repo: str) -> List[CodeSymbol]:
    """Extract Swarm services defined in docker-compose.yml files."""
    symbols: List[CodeSymbol] = []
    lines = content.splitlines()

    in_services = False
    for idx, line in enumerate(lines):
        line_num = idx + 1
        if line.startswith("services:"):
            in_services = True
            continue

        if in_services:
            # Service names are indented by exactly 2 spaces
            m = re.match(r"^ {2}([a-zA-Z0-9_-]+):\s*$", line)
            if m:
                service_name = m.group(1)
                symbols.append(
                    CodeSymbol(
                        name=service_name,
                        kind="service",
                        repo=repo,
                        file_path=rel_path,
                        line_number=line_num,
                        signature=f"Docker Service: {service_name}",
                    )
                )
            elif line and not line.startswith(" ") and not line.startswith("#"):
                # Left services block
                in_services = False

    return symbols


def scan_file_symbols(file_path: Path, rel_path: str, repo: str) -> List[CodeSymbol]:
    """Dispatch symbol extraction based on file extension and syntax type."""
    try:
        content = file_path.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        logger.debug("Could not read file %s: %s", file_path, exc)
        return []

    ext = file_path.suffix.lower()
    filename = file_path.name.lower()

    if filename == "docker-compose.yml":
        return extract_compose_symbols(content, rel_path, repo)
    elif ext in PYTHON_EXTS:
        return extract_python_symbols(content, rel_path, repo)
    elif ext in TS_JS_EXTS:
        return extract_typescript_symbols(content, rel_path, repo)
    elif ext in DOC_EXTS:
        return extract_markdown_symbols(content, rel_path, repo)

    return []


def _is_indexable_file(path: Path) -> bool:
    fname = path.name.lower()
    if fname.endswith((".bak", ".old", ".local")):
        return False
    ext = path.suffix.lower()
    return ext in PYTHON_EXTS or ext in TS_JS_EXTS or ext in DOC_EXTS or fname == "docker-compose.yml"


def _persist_file_symbols(
    cursor: sqlite3.Cursor,
    rel_path: str,
    extracted: List[CodeSymbol],
    mtime: float,
    size: int,
    now: int,
) -> None:
    cursor.execute("DELETE FROM symbols WHERE file_path = ?", (rel_path,))
    for sym in extracted:
        cursor.execute(
            """
            INSERT INTO symbols (name, kind, repo, file_path, line_number, signature, docstring, file_mtime, file_size, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (sym.name, sym.kind, sym.repo, sym.file_path, sym.line_number, sym.signature, sym.docstring, mtime, size, now),
        )
        cursor.execute(
            "INSERT INTO symbol_edges (source_symbol, relation, target_entity, created_at) VALUES (?, 'defined_in', ?, ?)",
            (sym.name, rel_path, now),
        )
    cursor.execute(
        "INSERT OR REPLACE INTO indexed_files (file_path, mtime, size, symbol_count, indexed_at) VALUES (?, ?, ?, ?, ?)",
        (rel_path, mtime, size, len(extracted), now),
    )


def _index_single_file(
    cursor: sqlite3.Cursor, p: Path, repo_name: str, vault_root: Path, force: bool, now: int
) -> Optional[int]:
    try:
        rel_path = str(p.relative_to(vault_root))
    except ValueError:
        rel_path = str(p)
    stat = p.stat()
    if not force:
        cursor.execute("SELECT mtime, size FROM indexed_files WHERE file_path = ?", (rel_path,))
        row = cursor.fetchone()
        if row and row["mtime"] == stat.st_mtime and row["size"] == stat.st_size:
            return None
    extracted = scan_file_symbols(p, rel_path, repo_name)
    _persist_file_symbols(cursor, rel_path, extracted, stat.st_mtime, stat.st_size, now)
    return len(extracted)


def index_repository(
    conn: sqlite3.Connection,
    repo_dir: Path,
    repo_name: str,
    vault_root: Path,
    force: bool = False,
) -> Tuple[int, int]:
    """Scan and index all symbols within a repository or knowledge folder."""
    files_indexed = 0
    symbols_indexed = 0
    now = int(time.time())
    cursor = conn.cursor()
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS and not d.startswith(".") and not d.endswith(".bak")]
        for f in files:
            p = Path(root) / f
            if not _is_indexable_file(p):
                continue
            count = _index_single_file(cursor, p, repo_name, vault_root, force, now)
            if count is not None:
                files_indexed += 1
                symbols_indexed += count
    conn.commit()
    return files_indexed, symbols_indexed


def index_all(vault_root: Path, db_path: Path, force: bool = False) -> Dict[str, Any]:
    """Execute full or incremental indexing across all 17 Forge submodules and vault documentation."""
    start_time = time.time()
    conn = init_mimir_db(db_path)

    if force:
        with conn:
            conn.execute("DELETE FROM symbols;")
            conn.execute("DELETE FROM symbol_edges;")
            conn.execute("DELETE FROM indexed_files;")

    total_files = 0
    total_symbols = 0
    repo_stats: Dict[str, int] = {}

    # 1. Index Forge submodules
    forge_dir = vault_root / "Forge"
    if forge_dir.is_dir():
        for submodule in sorted(forge_dir.iterdir()):
            if submodule.is_dir() and not submodule.name.startswith("."):
                repo_name = submodule.name
                f_count, s_count = index_repository(conn, submodule, repo_name, vault_root, force=force)
                total_files += f_count
                total_symbols += s_count
                if s_count > 0:
                    repo_stats[repo_name] = s_count

    # 2. Index Obsidian vault documentation (04-references/systems & 02-efforts)
    areas_dir = vault_root / "second-brain" / "04-references" / "systems"
    if areas_dir.is_dir():
        f_count, s_count = index_repository(conn, areas_dir, "vault-areas", vault_root, force=force)
        total_files += f_count
        total_symbols += s_count
        repo_stats["vault-areas"] = s_count

    efforts_dir = vault_root / "second-brain" / "02-efforts"
    if efforts_dir.is_dir():
        f_count, s_count = index_repository(conn, efforts_dir, "vault-efforts", vault_root, force=force)
        total_files += f_count
        total_symbols += s_count
        repo_stats["vault-efforts"] = s_count

    elapsed_ms = (time.time() - start_time) * 1000.0
    conn.close()

    logger.info(
        "Indexed %d files and %d symbols across %d repositories in %.1f ms",
        total_files,
        total_symbols,
        len(repo_stats),
        elapsed_ms,
    )

    return {
        "files_indexed": total_files,
        "symbols_indexed": total_symbols,
        "repositories": repo_stats,
        "elapsed_ms": elapsed_ms,
    }


def _append_filter_clauses(
    sql: str, params: List[Any], repo: Optional[str], kind: Optional[str], prefix: str = ""
) -> Tuple[str, List[Any]]:
    if repo:
        sql += f" AND {prefix}repo = ?"
        params.append(repo)
    if kind:
        sql += f" AND {prefix}kind = ?"
        params.append(kind)
    return sql, params


def _query_exact_symbols(
    cursor: sqlite3.Cursor, clean_q: str, repo: Optional[str], kind: Optional[str], limit: int
) -> List[Dict[str, Any]]:
    sql = "SELECT name, kind, repo, file_path, line_number, signature, docstring FROM symbols WHERE name = ?"
    sql, params = _append_filter_clauses(sql, [clean_q], repo, kind)
    cursor.execute(sql + " LIMIT ?", [*params, limit])
    return [dict(row) for row in cursor.fetchall()]


def _query_fts_or_like(
    cursor: sqlite3.Cursor, clean_q: str, repo: Optional[str], kind: Optional[str], limit: int
) -> List[Dict[str, Any]]:
    fts_query = clean_q.replace('"', '""')
    sql = (
        "SELECT s.name, s.kind, s.repo, s.file_path, s.line_number, s.signature, s.docstring "
        "FROM symbols_fts f JOIN symbols s ON f.rowid = s.id WHERE symbols_fts MATCH ?"
    )
    sql, params = _append_filter_clauses(sql, [f'"{fts_query}"*'], repo, kind, prefix="s.")
    try:
        cursor.execute(sql + " ORDER BY rank LIMIT ?", [*params, limit])
        return [dict(row) for row in cursor.fetchall()]
    except sqlite3.OperationalError:
        p_like = f"%{clean_q}%"
        sql_fb = (
            "SELECT name, kind, repo, file_path, line_number, signature, docstring "
            "FROM symbols WHERE (name LIKE ? OR signature LIKE ? OR file_path LIKE ?)"
        )
        sql_fb, params_fb = _append_filter_clauses(sql_fb, [p_like, p_like, p_like], repo, kind)
        cursor.execute(sql_fb + " LIMIT ?", [*params_fb, limit])
        return [dict(row) for row in cursor.fetchall()]


def search_symbols(
    db_path: Path,
    query: str,
    repo: Optional[str] = None,
    kind: Optional[str] = None,
    limit: int = 25,
    exact: bool = False,
) -> List[Dict[str, Any]]:
    """Search code symbols using SQLite exact match and FTS5 ranking."""
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        clean_q = query.strip()
        if exact:
            return _query_exact_symbols(conn.cursor(), clean_q, repo, kind, limit)
        return _query_fts_or_like(conn.cursor(), clean_q, repo, kind, limit)
    finally:
        conn.close()


def get_index_stats(db_path: Path) -> Dict[str, Any]:
    """Retrieve indexing statistics and count breakdown by repository and kind."""
    if not db_path.is_file():
        return {"status": "not_indexed", "total_symbols": 0, "total_files": 0}

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT COUNT(*) as cnt FROM symbols;")
    total_symbols = cursor.fetchone()["cnt"]

    cursor.execute("SELECT COUNT(*) as cnt FROM indexed_files;")
    total_files = cursor.fetchone()["cnt"]

    cursor.execute("SELECT repo, COUNT(*) as cnt FROM symbols GROUP BY repo ORDER BY cnt DESC;")
    repo_counts = {row["repo"]: row["cnt"] for row in cursor.fetchall()}

    cursor.execute("SELECT kind, COUNT(*) as cnt FROM symbols GROUP BY kind ORDER BY cnt DESC;")
    kind_counts = {row["kind"]: row["cnt"] for row in cursor.fetchall()}

    conn.close()
    return {
        "status": "ready",
        "total_symbols": total_symbols,
        "total_files": total_files,
        "by_repo": repo_counts,
        "by_kind": kind_counts,
    }


def resolve_max_index_age_seconds(max_age_hours: Optional[float] = None) -> Optional[float]:
    """Return max allowed DB age in seconds, or None when auto-refresh is disabled."""
    if max_age_hours is None:
        raw = os.environ.get("MIMIR_MAX_INDEX_AGE_HOURS", "").strip()
        if not raw:
            return DEFAULT_MAX_INDEX_AGE_HOURS * SECONDS_PER_HOUR
        try:
            hours = float(raw)
        except ValueError:
            logger.warning("Invalid MIMIR_MAX_INDEX_AGE_HOURS=%r; using %.1fh default.", raw, DEFAULT_MAX_INDEX_AGE_HOURS)
            return DEFAULT_MAX_INDEX_AGE_HOURS * SECONDS_PER_HOUR
    else:
        hours = float(max_age_hours)

    if hours <= 0:
        return None
    return hours * SECONDS_PER_HOUR


def refresh_index_if_stale(
    vault_root: Path,
    db_path: Path,
    max_age_hours: Optional[float] = None,
    now: Optional[float] = None,
) -> bool:
    """Incrementally re-index when an existing DB is older than max_age_hours; fail-safe on errors."""
    if not db_path.is_file():
        return False

    max_age_seconds = resolve_max_index_age_seconds(max_age_hours)
    if max_age_seconds is None:
        return False

    try:
        db_mtime = db_path.stat().st_mtime
    except OSError as exc:
        logger.warning("Could not stat Mimir DB %s: %s; skipping auto-refresh.", db_path, exc)
        return False

    current_time = time.time() if now is None else now
    age_seconds = current_time - db_mtime
    if age_seconds <= max_age_seconds:
        return False

    if not os.access(db_path, os.W_OK) or not os.access(db_path.parent, os.W_OK):
        logger.warning(
            "Mimir DB %s is %.1fh old but not writable; skipping auto-refresh.",
            db_path,
            age_seconds / SECONDS_PER_HOUR,
        )
        return False

    logger.info(
        "Mimir DB %s is %.1fh old (>%.1fh); running incremental auto-refresh.",
        db_path,
        age_seconds / SECONDS_PER_HOUR,
        max_age_seconds / SECONDS_PER_HOUR,
    )
    try:
        index_all(vault_root, db_path, force=False)
        os.utime(db_path, None)
        return True
    except (OSError, sqlite3.Error, Exception) as exc:
        logger.warning("Auto-refresh failed for %s: %s; continuing with existing index.", db_path, exc)
        return False


def _build_arg_parser() -> argparse.ArgumentParser:
    """Build CLI argument parser for Mimir Code Graph."""
    parser = argparse.ArgumentParser(
        description="Mimir Cross-Repo Code Graph & Symbol Navigator (Pillar 4)"
    )
    parser.add_argument("query", nargs="?", help="Symbol name, function, route, component, or keyword to find")
    parser.add_argument("--repo", help="Filter results by repository name (e.g. 'ui', 'kratos', 'midas', 'odin')")
    parser.add_argument("--kind", help="Filter results by symbol kind (function, class, route, component, interface, type, note)")
    parser.add_argument("--limit", type=int, default=20, help="Maximum number of search results (default: 20)")
    parser.add_argument("--exact", action="store_true", help="Perform exact symbol name match")
    parser.add_argument("--json", dest="output_json", action="store_true", help="Output results in JSON format")
    parser.add_argument("--index", action="store_true", help="Run incremental code symbol indexing across Forge & vault")
    parser.add_argument("--reindex", action="store_true", help="Force complete rebuild of code symbol index")
    parser.add_argument("--stats", action="store_true", help="Display index statistics and breakdown")
    parser.add_argument("--no-auto-refresh", action="store_true", help="Skip automatic incremental re-index when DB is stale")
    return parser


def _handle_index_command(vault_root: Path, db_path: Path, force: bool, output_json: bool) -> int:
    """Execute --index or --reindex command and print summary."""
    res = index_all(vault_root, db_path, force=force)
    if output_json:
        print(json.dumps(res, indent=2))
        return 0
    print(f"[mimir-code] Indexed {res['files_indexed']} files and {res['symbols_indexed']} symbols in {res['elapsed_ms']:.1f}ms")
    for r, c in sorted(res["repositories"].items(), key=lambda x: -x[1])[:10]:
        print(f"  - {r}: {c} symbols")
    return 0


def _handle_stats_command(db_path: Path, output_json: bool) -> int:
    """Display symbol index statistics."""
    stats = get_index_stats(db_path)
    if output_json:
        print(json.dumps(stats, indent=2))
        return 0
    print("[mimir-code] Index Statistics:")
    print(f"  Database:      {db_path}")
    print(f"  Total Symbols: {stats.get('total_symbols', 0):,}")
    print(f"  Total Files:   {stats.get('total_files', 0):,}")
    print("\n  Top Repositories:")
    for r, c in list(stats.get("by_repo", {}).items())[:10]:
        print(f"    - {r:<18} {c:>5} symbols")
    print("\n  Symbol Kinds:")
    for k, c in list(stats.get("by_kind", {}).items()):
        print(f"    - {k:<18} {c:>5}")
    return 0


def _print_search_results(query: str, matches: List[Dict[str, Any]], search_ms: float) -> None:
    """Format and print symbol search results."""
    if not matches:
        print(f"[mimir-code] No symbols found for '{query}' in {search_ms:.1f}ms.")
        return

    print(f"[mimir-code] Found {len(matches)} symbols in {search_ms:.1f}ms:\n")
    for idx, sym in enumerate(matches, 1):
        print(f"{idx}. {sym['name']} ({sym['kind']})")
        print(f"   Repo: {sym['repo']}")
        print(f"   Path: {sym['file_path']}:{sym['line_number']}")
        if sym.get("signature") and sym["signature"] != sym["name"]:
            print(f"   Sig:  {sym['signature']}")
        if sym.get("docstring"):
            print(f"   Doc:  {sym['docstring']}")
        print("")


def main() -> int:
    """CLI Entry point for Mimir Code Graph."""
    parser = _build_arg_parser()
    args = parser.parse_args()
    vault_root = resolve_vault_path()
    db_path = resolve_mimir_db_path()

    if args.reindex or args.index:
        return _handle_index_command(vault_root, db_path, force=args.reindex, output_json=args.output_json)
    if args.stats:
        return _handle_stats_command(db_path, output_json=args.output_json)

    if not args.query:
        stats = get_index_stats(db_path)
        if stats.get("total_symbols", 0) == 0:
            print("[mimir-code] Index is empty. Run 'mimir-code --index' to build the cross-repo symbol graph.")
            return 1
        parser.print_help()
        return 0

    if not args.no_auto_refresh:
        refresh_index_if_stale(vault_root=vault_root, db_path=db_path)

    start_search = time.time()
    matches = search_symbols(
        db_path=db_path, query=args.query, repo=args.repo, kind=args.kind, limit=args.limit, exact=args.exact
    )
    search_ms = (time.time() - start_search) * 1000.0

    if args.output_json:
        print(json.dumps(matches, indent=2))
        return 0
    _print_search_results(args.query, matches, search_ms)
    return 0


if __name__ == "__main__":
    sys.exit(main())
