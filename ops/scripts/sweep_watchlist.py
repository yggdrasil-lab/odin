#!/usr/bin/env python3
"""
Automated watchlist sweep runner across vault areas.
Standard library only.
"""

# ============================================================================
# 1. IMPORTS & CONSTANTS
# ============================================================================
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Sequence
import urllib.error
import urllib.parse
import urllib.request

def _normalize_searxng_url(raw_url: str) -> str:
    clean = raw_url.rstrip("/")
    return clean if clean.endswith("/search") else f"{clean}/search"


SEARXNG_URL = _normalize_searxng_url(os.environ.get("SEARXNG_URL", "http://poseidon_searxng:8080"))
GITHUB_API = "https://api.github.com/repos"
STATE_DIR_DEFAULT = os.path.join(os.environ.get("OPS_STATE_DIR", "/opt/ops"), "topic-watches")
DEFAULT_CHANNEL_ID = os.environ.get("DISCORD_CHANNEL_WATCH_ID", "")

SLUG_ALIASES = {
    "artificial_intelligence_watchlist": "ai_watch",
    "infrastructure_homelab_watchlist": "infrastructure_watch",
}


# ============================================================================
# 2. DOMAIN MODELS (Pure Data - Zero I/O)
# ============================================================================
@dataclass(frozen=True)
class WatchlistSpec:
    path: str
    title: str
    slug: str
    channel_id: str
    repos: list[str] = field(default_factory=list)
    queries: list[str] = field(default_factory=list)
    raw: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "title": self.title,
            "slug": self.slug,
            "channel_id": self.channel_id,
            "repos": list(self.repos),
            "queries": list(self.queries),
            "raw": self.raw,
        }


@dataclass(frozen=True)
class SweepItem:
    title: str
    snippet: str
    url: str | None
    source: str
    repo: str | None = None
    tag: str | None = None
    query: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "title": self.title,
            "snippet": self.snippet,
            "url": self.url,
            "source": self.source,
        }
        if self.repo is not None:
            d["repo"] = self.repo
        if self.tag is not None:
            d["tag"] = self.tag
        if self.query is not None:
            d["query"] = self.query
        return d


# ============================================================================
# 3. GATEWAY / ADAPTER
# ============================================================================
class WatchlistGateway:
    """Encapsulates all HTTP requests, subprocess token checks, and filesystem state I/O."""

    def get_github_token(self) -> str | None:
        for var in ["GITHUB_TOKEN", "GH_TOKEN", "GH_SETUP_TOKEN"]:
            val = os.environ.get(var)
            if val:
                return val
        try:
            proc = subprocess.run(
                ["gh", "auth", "token"],
                capture_output=True,
                text=True,
                timeout=3,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                return proc.stdout.strip()
        except Exception:
            pass
        return None

    def searxng_search(self, query: str, limit: int = 3, time_range: str = "") -> list[dict[str, Any]]:
        params = {"format": "json", "q": query}
        if time_range:
            params["time_range"] = time_range
        url = f"{SEARXNG_URL}?{urllib.parse.urlencode(params)}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "HermesTopicWatch/1.0"})
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return data.get("results", [])[:limit]
        except Exception as e:
            return [{"error": str(e), "query": query}]

    def github_releases(
        self,
        owner_repo: str,
        limit: int = 3,
        since_tag: str | None = None,
    ) -> list[dict[str, Any]]:
        url = f"{GITHUB_API}/{owner_repo}/releases?per_page={limit}"
        headers = {
            "User-Agent": "HermesTopicWatch/1.0",
            "Accept": "application/vnd.github+json",
        }
        token = self.get_github_token()
        if token:
            headers["Authorization"] = f"token {token}"

        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return filter_github_releases_payload(data, since_tag=since_tag)
        except Exception as e:
            return [{"error": str(e), "repo": owner_repo}]

    def flaresolverr_fetch(self, target_url: str, timeout_ms: int = 30000) -> str | None:
        solver_url = os.environ.get("FLARESOLVERR_URL", "http://flaresolverr:8191/v1")
        payload = {"cmd": "request.get", "url": target_url, "maxTimeout": timeout_ms}
        try:
            req = urllib.request.Request(
                solver_url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=35) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("status") == "ok":
                    return data.get("solution", {}).get("response", "")
        except Exception:
            pass
        return None

    def camofox_fetch(self, target_url: str, user_id: str = "topic-watch") -> str | None:
        base_url = os.environ.get("CAMOFOX_URL", "http://camofox:9377")
        try:
            init_req = urllib.request.Request(
                f"{base_url}/tabs",
                data=json.dumps({"userId": user_id, "sessionKey": "default"}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(init_req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                tab_id = data.get("tabId")
            if not tab_id:
                return None

            nav_req = urllib.request.Request(
                f"{base_url}/tabs/{tab_id}/navigate",
                data=json.dumps({"url": target_url, "userId": user_id}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(nav_req, timeout=20) as resp:
                nav_data = json.loads(resp.read().decode("utf-8"))
                if not nav_data.get("ok"):
                    return None

            snap_url = f"{base_url}/tabs/{tab_id}/snapshot?userId={urllib.parse.quote(user_id)}"
            snap_req = urllib.request.Request(snap_url)
            with urllib.request.urlopen(snap_req, timeout=15) as resp:
                snap_data = json.loads(resp.read().decode("utf-8"))
                return snap_data.get("snapshot", "")
        except Exception:
            pass
        return None

    def exists(self, path: str) -> bool:
        return os.path.exists(path)

    def list_dir(self, path: str) -> list[str]:
        return os.listdir(path) if os.path.exists(path) else []

    def makedirs(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    def read_text(self, path: str) -> str:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    def write_text(self, path: str, content: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)

    def list_watchlists(self) -> list[str]:
        env_vault = os.environ.get("VAULT_PATH") or os.environ.get("OBSIDIAN_VAULT_PATH")
        if env_vault:
            vault_base = os.path.join(env_vault, "second-brain", "Areas")
        else:
            vault_base = "/app/vault/second-brain/Areas"
            if not os.path.exists(vault_base) and os.path.exists("/opt/atlas/vault/second-brain/Areas"):
                vault_base = "/opt/atlas/vault/second-brain/Areas"
        notes = glob.glob(f"{vault_base}/**/*Watchlist*.md", recursive=True)
        return sorted(notes)


# ============================================================================
# 4. PURE BUSINESS LOGIC & EVALUATORS (Zero I/O, Zero Print)
# ============================================================================
def filter_github_releases_payload(
    data: Any,
    since_tag: str | None = None,
) -> list[dict[str, Any]]:
    if not isinstance(data, list):
        return []
    results: list[dict[str, Any]] = []
    for r in data:
        if not isinstance(r, dict) or "tag_name" not in r:
            continue
        tag = r.get("tag_name")
        if since_tag and tag == since_tag:
            break
        results.append(
            {
                "tag_name": tag,
                "name": r.get("name"),
                "published_at": r.get("published_at"),
                "url": r.get("html_url"),
                "body": (r.get("body") or "").split("\n")[:5],
            }
        )
    return results


def resolve_slug(slug: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9_-]", "_", slug).lower().strip("_")
    clean = re.sub(r"_+", "_", clean)
    return SLUG_ALIASES.get(clean, clean)


def parse_watchlist_markdown(
    path: str,
    content: str,
    state_repos: Sequence[str] = (),
) -> WatchlistSpec:
    title_m = re.search(r"^#\s+(.+)$", content, re.M)
    title = title_m.group(1).strip() if title_m else os.path.basename(path).replace(".md", "")
    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", title).lower().strip("_")

    channel_id = DEFAULT_CHANNEL_ID
    dest_m = re.search(r"##\s*4\.\s*Cadence\s*&\s*Destination.*?(?=\n##|\Z)", content, re.S | re.I)
    if dest_m:
        dest_text = dest_m.group(0)
        id_m = re.search(r"(\d{17,20})", dest_text)
        if id_m:
            channel_id = id_m.group(1)

    repos: list[str] = []
    queries: list[str] = []
    entities_m = re.search(r"##\s*2\.\s*Monitored\s*Entities.*?(?=\n##|\Z)", content, re.S | re.I)
    if entities_m:
        ent_text = entities_m.group(0)
        repo_matches = re.findall(r"(?:github\.com/|`)([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)(?:`|\b)", ent_text)
        for r in repo_matches:
            if "/" in r and not r.startswith("http") and r not in repos:
                repos.append(r)
        query_matches = re.findall(r"\"([^\"]+)\"", ent_text)
        for q in query_matches:
            if q not in queries and len(q) > 3:
                queries.append(q)

    for r in state_repos:
        if r not in repos:
            repos.append(r)

    if not queries:
        topics_m = re.search(r"##\s*1\.\s*Focus\s*Topics.*?(?=\n##|\Z)", content, re.S | re.I)
        if topics_m:
            for line in topics_m.group(0).split("\n"):
                m = re.search(r"-\s+\*\*([^*:]+):?\*\*:?\s*(.+)$", line)
                if m:
                    theme = m.group(1).strip()
                    sample = m.group(2).split(",")[0].strip().rstrip(".")
                    queries.append(f"{theme} {sample}")

    return WatchlistSpec(
        path=path,
        title=title,
        slug=slug,
        channel_id=channel_id,
        repos=repos,
        queries=queries,
        raw=content,
    )


def get_github_token(gateway: WatchlistGateway | None = None) -> str | None:
    gw = gateway or WatchlistGateway()
    return gw.get_github_token()


def searxng_search(
    query: str,
    limit: int = 3,
    time_range: str = "",
    gateway: WatchlistGateway | None = None,
) -> list[dict[str, Any]]:
    gw = gateway or WatchlistGateway()
    return gw.searxng_search(query, limit=limit, time_range=time_range)


def github_releases(
    owner_repo: str,
    limit: int = 3,
    since_tag: str | None = None,
    gateway: WatchlistGateway | None = None,
) -> list[dict[str, Any]]:
    gw = gateway or WatchlistGateway()
    return gw.github_releases(owner_repo, limit=limit, since_tag=since_tag)


def flaresolverr_fetch(
    target_url: str,
    timeout_ms: int = 30000,
    gateway: WatchlistGateway | None = None,
) -> str | None:
    gw = gateway or WatchlistGateway()
    return gw.flaresolverr_fetch(target_url, timeout_ms=timeout_ms)


def camofox_fetch(
    target_url: str,
    user_id: str = "topic-watch",
    gateway: WatchlistGateway | None = None,
) -> str | None:
    gw = gateway or WatchlistGateway()
    return gw.camofox_fetch(target_url, user_id=user_id)


def find_repo_state(
    repo: str,
    state_dir: str = STATE_DIR_DEFAULT,
    gateway: WatchlistGateway | None = None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Finds existing state slug and record for a given repository."""
    gw = gateway or WatchlistGateway()
    if gw.exists(state_dir):
        for fname in gw.list_dir(state_dir):
            if fname.endswith(".json"):
                path = os.path.join(state_dir, fname)
                try:
                    data = json.loads(gw.read_text(path))
                    if repo in data.get("repos", {}):
                        slug = data.get("slug") or fname[:-5]
                        return slug, data
                except Exception:
                    continue
    return None, None


def get_state_path(
    slug: str,
    state_dir: str = STATE_DIR_DEFAULT,
    gateway: WatchlistGateway | None = None,
) -> str:
    gw = gateway or WatchlistGateway()
    gw.makedirs(state_dir)
    clean_slug = resolve_slug(slug)
    return os.path.join(state_dir, f"{clean_slug}.json")


def load_state(
    slug: str,
    state_dir: str = STATE_DIR_DEFAULT,
    gateway: WatchlistGateway | None = None,
) -> dict[str, Any]:
    gw = gateway or WatchlistGateway()
    path = get_state_path(slug, state_dir, gateway=gw)
    if gw.exists(path):
        try:
            return json.loads(gw.read_text(path))
        except Exception:
            pass
    return {"slug": slug, "repos": {}, "last_sweep": None}


def save_state(
    slug: str,
    state: dict[str, Any],
    state_dir: str = STATE_DIR_DEFAULT,
    gateway: WatchlistGateway | None = None,
) -> str:
    gw = gateway or WatchlistGateway()
    path = get_state_path(slug, state_dir, gateway=gw)
    state["last_sweep"] = datetime.now(timezone.utc).isoformat()
    gw.write_text(path, json.dumps(state, indent=2))
    return path


def parse_watchlist_note(
    path: str,
    state_dir: str = STATE_DIR_DEFAULT,
    gateway: WatchlistGateway | None = None,
) -> dict[str, Any] | None:
    gw = gateway or WatchlistGateway()
    if not gw.exists(path):
        return None
    content = gw.read_text(path)
    prelim = parse_watchlist_markdown(path, content)
    resolved = resolve_slug(prelim.slug)
    state = load_state(resolved, state_dir=state_dir, gateway=gw)
    spec = parse_watchlist_markdown(path, content, state_repos=list(state.get("repos", {}).keys()))
    return spec.to_dict()


def list_watchlists(gateway: WatchlistGateway | None = None) -> list[str]:
    gw = gateway or WatchlistGateway()
    return gw.list_watchlists()


def execute_sweep(
    data: dict[str, Any],
    slug: str,
    state: dict[str, Any],
    gateway: WatchlistGateway | None = None,
) -> dict[str, Any]:
    gw = gateway or WatchlistGateway()
    all_items: list[dict[str, Any]] = []
    pending_cursors: dict[str, Any] = {}
    for r in data.get("repos", []):
        since = state.get("repos", {}).get(r, {}).get("last_tag")
        rels = gw.github_releases(r, since_tag=since)
        for rel in rels:
            tag = rel.get("tag_name") or rel.get("tag")
            if isinstance(rel, dict) and tag:
                snippet = "\n".join(rel.get("body", [])) if isinstance(rel.get("body"), list) else str(rel.get("body"))
                all_items.append(
                    SweepItem(
                        title=f"[{r}] Release {tag}: {rel.get('name') or ''}",
                        snippet=snippet,
                        url=rel.get("url"),
                        repo=r,
                        tag=tag,
                        source="github_release",
                    ).to_dict()
                )
        if rels and isinstance(rels[0], dict) and "tag_name" in rels[0]:
            pending_cursors[r] = {
                "last_tag": rels[0]["tag_name"],
                "published_at": rels[0].get("published_at"),
            }
    for q in data.get("queries", []):
        s_results = gw.searxng_search(q, limit=3)
        for s in s_results:
            if isinstance(s, dict) and "title" in s:
                all_items.append(
                    SweepItem(
                        title=s.get("title", ""),
                        snippet=s.get("content") or s.get("description") or "",
                        url=s.get("url"),
                        query=q,
                        source="searxng_search",
                    ).to_dict()
                )
    return {
        "slug": slug,
        "title": data["title"],
        "channel_id": data["channel_id"],
        "count": len(all_items),
        "items": all_items,
        "pending_cursors": pending_cursors,
    }


# ============================================================================
# 5. PRESENTATION & CLI ENTRYPOINT
# ============================================================================
def main(
    argv: Sequence[str] | None = None,
    gateway: WatchlistGateway | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Sweep watchlist sources and generate digests")
    parser.add_argument("--path", help="Path to a specific Watchlist markdown file")
    parser.add_argument("--list", action="store_true", help="List all discovered watchlist files")
    parser.add_argument("--query", help="Run a test query via internal SearXNG")
    parser.add_argument("--scrape", help="Fetch a protected URL via FlareSolverr")
    parser.add_argument("--camofox", help="Fetch a protected URL via Poseidon Camofox")
    parser.add_argument("--sweep", action="store_true", help="Execute full sweep of repos and queries")
    parser.add_argument("--commit-pending", help="JSON file or string of pending_cursors to commit")
    parser.add_argument("--repo", help="Fetch GitHub releases via REST API (owner/repo)")
    parser.add_argument("--since-tag", help="Only return releases newer than this tag")
    parser.add_argument("--slug", help="Explicit state slug (defaults to note slug)")
    parser.add_argument("--state-dir", default=STATE_DIR_DEFAULT, help="Directory for state cursors")
    parser.add_argument("--record-state", action="store_true", help="Update state cursor file after sweep")
    parser.add_argument("--show-state", action="store_true", help="Display current state for slug or note")

    args = parser.parse_args(argv)
    gw = gateway or WatchlistGateway()

    if args.commit_pending:
        if gw.exists(args.commit_pending):
            cdata = json.loads(gw.read_text(args.commit_pending))
        else:
            cdata = json.loads(args.commit_pending)
        slug = args.slug or cdata.get("slug")
        if not slug and gw.exists(args.commit_pending):
            stem = Path(args.commit_pending).stem
            if stem and stem != "pending_cursors":
                slug = stem
        cursors = (
            cdata.get("pending_cursors")
            or cdata.get("repos")
            or (
                cdata
                if isinstance(cdata, dict) and not any(k in cdata for k in ["slug", "items", "count"])
                else {}
            )
        )
        if not slug and cursors:
            first_repo = next(iter(cursors.keys()))
            found_slug, _ = find_repo_state(first_repo, args.state_dir, gateway=gw)
            slug = found_slug
        if not slug:
            print(
                "Error: slug required to commit pending cursors (pass --slug <name> or include 'slug' in JSON)",
                file=sys.stderr,
            )
            sys.exit(1)
        state = load_state(slug, args.state_dir, gateway=gw)
        state.setdefault("repos", {}).update(cursors)
        save_path = save_state(slug, state, args.state_dir, gateway=gw)
        print(f"Committed {len(cursors)} cursors to {save_path}")
        return 0

    if args.list:
        notes = list_watchlists(gateway=gw)
        for n in notes:
            meta = parse_watchlist_note(n, state_dir=args.state_dir, gateway=gw)
            if meta:
                print(f"{n} -> title='{meta['title']}' channel={meta['channel_id']}")
        return 0

    if args.repo:
        since = args.since_tag
        slug = args.slug
        if not slug:
            found_slug, _ = find_repo_state(args.repo, args.state_dir, gateway=gw)
            slug = found_slug or args.repo.replace("/", "_")
        if not since:
            state = load_state(slug, args.state_dir, gateway=gw)
            since = state.get("repos", {}).get(args.repo, {}).get("last_tag")
        releases = github_releases(args.repo, since_tag=since, gateway=gw)
        print(
            json.dumps(
                {
                    "repo": args.repo,
                    "since_tag": since,
                    "count": len(releases),
                    "authenticated": bool(get_github_token(gateway=gw)),
                    "releases": releases,
                },
                indent=2,
            )
        )

        if args.record_state and releases and isinstance(releases[0], dict) and "tag_name" in releases[0]:
            state = load_state(slug, args.state_dir, gateway=gw)
            state.setdefault("repos", {})[args.repo] = {
                "last_tag": releases[0]["tag_name"],
                "published_at": releases[0].get("published_at"),
            }
            save_path = save_state(slug, state, args.state_dir, gateway=gw)
            print(f"Recorded state to {save_path}", file=sys.stderr)
        return 0

    if args.camofox:
        html_out = camofox_fetch(args.camofox, gateway=gw)
        if html_out:
            print(html_out[:2000])
            return 0
        print(f"Failed to fetch {args.camofox} via Camofox", file=sys.stderr)
        sys.exit(1)

    if args.scrape:
        html_out = flaresolverr_fetch(args.scrape, gateway=gw)
        if html_out:
            print(html_out[:2000])
            return 0
        print(f"Failed to fetch {args.scrape} via FlareSolverr", file=sys.stderr)
        sys.exit(1)

    if args.query:
        res = searxng_search(args.query, gateway=gw)
        print(json.dumps(res, indent=2))
        return 0

    if args.path:
        data = parse_watchlist_note(args.path, state_dir=args.state_dir, gateway=gw)
        if not data:
            print(f"Watchlist not found: {args.path}", file=sys.stderr)
            sys.exit(1)
        slug = args.slug or data["slug"]
        state = load_state(slug, args.state_dir, gateway=gw)
        if args.show_state:
            print(json.dumps(state, indent=2))
            return 0

        if args.sweep:
            out = execute_sweep(data, slug, state, gateway=gw)
            if args.record_state and out["pending_cursors"]:
                state.setdefault("repos", {}).update(out["pending_cursors"])
                save_state(slug, state, args.state_dir, gateway=gw)
            print(json.dumps(out, indent=2))
            return 0

        print(f"Parsed {data['title']}:")
        print(f"  Slug: {data['slug']}")
        print(f"  Target Channel ID: {data['channel_id']}")
        print(f"  Auth Available: {bool(get_github_token(gateway=gw))}")
        print(f"  Discovered Repos ({len(data.get('repos', []))}): {', '.join(data.get('repos', []))}")
        print(f"  Discovered Queries ({len(data.get('queries', []))}): {', '.join(data.get('queries', []))}")
        print(f"  State Path: {get_state_path(slug, args.state_dir, gateway=gw)}")
        print(f"  Last Sweep: {state.get('last_sweep')}")
        return 0

    notes = list_watchlists(gateway=gw)
    print(f"Discovered {len(notes)} watchlist notes across vault areas.")
    return 0


if __name__ == "__main__":
    main()
