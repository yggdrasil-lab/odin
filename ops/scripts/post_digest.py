#!/usr/bin/env python3
"""
Post markdown digests to Discord forum channels with automatic chunking.
Standard library only.
"""

# ============================================================================
# 1. IMPORTS & CONSTANTS
# ============================================================================
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import os
import sys
from typing import Any, Sequence
import urllib.error
import urllib.request

DISCORD_API = "https://discord.com/api/v10"
DEFAULT_FORUM_CHANNEL_ID = os.environ.get("DISCORD_CHANNEL_WATCH_ID", "")
DEFAULT_CHUNK_LIMIT = 1900


# ============================================================================
# 2. DOMAIN MODELS (Pure Data - Zero I/O)
# ============================================================================
@dataclass(frozen=True)
class DigestPostRequest:
    channel_id: str
    title: str
    chunks: tuple[str, ...]


@dataclass(frozen=True)
class DigestPostResult:
    thread_id: str
    title: str
    chunk_count: int


# ============================================================================
# 3. GATEWAY / ADAPTER
# ============================================================================
class DiscordDigestGateway:
    """Encapsulates environment/file token resolution, file reads, and Discord REST calls."""

    def get_token(self) -> str:
        token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
        if token:
            return token
        raise ValueError("DISCORD_BOT_TOKEN not found in environment")

    def read_file(self, path: str) -> str:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    def post_json(self, url: str, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": f"Bot {token}",
                "Content-Type": "application/json",
                "User-Agent": "HermesTopicWatch/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}


# ============================================================================
# 4. PURE BUSINESS LOGIC & EVALUATORS (Zero I/O, Zero Print)
# ============================================================================
def get_token(gateway: DiscordDigestGateway | None = None) -> str:
    gw = gateway or DiscordDigestGateway()
    return gw.get_token()


def chunk_text(text: str, limit: int = DEFAULT_CHUNK_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    lines = text.split("\n")
    current: list[str] = []
    current_len = 0
    for line in lines:
        if current_len + len(line) + 1 > limit:
            if current:
                chunks.append("\n".join(current))
                current = [line]
                current_len = len(line)
            else:
                chunks.append(line[:limit])
                current = [line[limit:]]
                current_len = len(line[limit:])
        else:
            current.append(line)
            current_len += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


def build_post_request(channel_id: str, title: str, content: str, limit: int = DEFAULT_CHUNK_LIMIT) -> DigestPostRequest:
    chunks = chunk_text(content, limit=limit)
    return DigestPostRequest(
        channel_id=channel_id,
        title=title[:100],
        chunks=tuple(chunks),
    )


def post_forum_thread(
    token: str,
    channel_id: str,
    title: str,
    chunks: Sequence[str],
    gateway: DiscordDigestGateway | None = None,
) -> str:
    gw = gateway or DiscordDigestGateway()
    starter = chunks[0]
    payload = {
        "name": title[:100],
        "message": {"content": starter},
    }
    url = f"{DISCORD_API}/channels/{channel_id}/threads"
    res = gw.post_json(url, token, payload)
    thread_id = str(res["id"])

    for follow_up in chunks[1:]:
        post_url = f"{DISCORD_API}/channels/{thread_id}/messages"
        msg_payload = {"content": follow_up}
        gw.post_json(post_url, token, msg_payload)

    return thread_id


# ============================================================================
# 5. PRESENTATION & CLI ENTRYPOINT
# ============================================================================
def main(
    argv: Sequence[str] | None = None,
    gateway: DiscordDigestGateway | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="Post digest to Discord forum channel")
    parser.add_argument("--channel-id", default=DEFAULT_FORUM_CHANNEL_ID, help="Discord forum channel ID")
    parser.add_argument("--title", required=True, help="Thread title")
    parser.add_argument("--content", help="Markdown content string")
    parser.add_argument("--file", help="Path to markdown file containing digest")

    args = parser.parse_args(argv)
    gw = gateway or DiscordDigestGateway()

    if not args.content and not args.file:
        print("Error: either --content or --file must be provided", file=sys.stderr)
        sys.exit(1)

    if args.file:
        content = gw.read_file(args.file)
    else:
        content = args.content

    try:
        token = gw.get_token()
        req_model = build_post_request(args.channel_id, args.title, content, limit=DEFAULT_CHUNK_LIMIT)
        thread_id = post_forum_thread(
            token,
            req_model.channel_id,
            args.title,
            req_model.chunks,
            gateway=gw,
        )
        print(f"SUCCESS: thread_id={thread_id} title='{args.title}' chunks={len(req_model.chunks)}")
        return 0
    except Exception as e:
        print(f"FAILED: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
