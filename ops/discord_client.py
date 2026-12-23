"""Discord Bot REST API client with Forum/Media thread routing and failure DMs."""

from __future__ import annotations

import json
from typing import Any, Callable
import urllib.error
import urllib.request

DISCORD_API_BASE = "https://discord.com/api/v10"
USER_AGENT = "Yggdrasil-OdinOps/1.0 (DiscordBot)"
DEFAULT_CHUNK_LIMIT = 1900
FORUM_CHANNEL_TYPES = frozenset({15, 16})


class DiscordError(RuntimeError):
    """Raised when a Discord REST API request fails."""


def _split_long_line(line: str, limit: int) -> list[str]:
    return [line[i : i + limit] for i in range(0, len(line), limit)]


def chunk_markdown(text: str, limit: int = DEFAULT_CHUNK_LIMIT) -> list[str]:
    if limit <= 0:
        raise ValueError("chunk limit must be positive")
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.split("\n"):
        if len(line) > limit:
            if current:
                chunks.append("\n".join(current))
                current, current_len = [], 0
            pieces = _split_long_line(line, limit)
            chunks.extend(pieces[:-1])
            current, current_len = [pieces[-1]], len(pieces[-1])
            continue
        added = len(line) + (1 if current else 0)
        if current_len + added > limit:
            chunks.append("\n".join(current))
            current, current_len = [line], len(line)
        else:
            current.append(line)
            current_len += added
    if current:
        chunks.append("\n".join(current))
    return chunks


class DiscordClient:
    """Minimal stdlib Discord Bot REST client for odin_ops."""

    def __init__(
        self,
        bot_token: str,
        *,
        api_base: str = DISCORD_API_BASE,
        timeout: float = 15.0,
        opener: Callable[..., Any] | None = None,
    ) -> None:
        clean_token = (bot_token or "").strip()
        if not clean_token:
            raise ValueError("DISCORD_BOT_TOKEN is required")
        self._token = clean_token
        self._api_base = api_base.rstrip("/")
        self._timeout = timeout
        self._opener = opener or urllib.request.urlopen

    def _request_json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self._api_base}{path}"
        headers = {
            "Authorization": f"Bot {self._token}",
            "User-Agent": USER_AGENT,
        }
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self._opener(req, timeout=self._timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise DiscordError(f"Discord {method} {path} failed with HTTP {exc.code}: {detail}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise DiscordError(f"Discord {method} {path} request error: {exc}") from exc

    def get_channel(self, channel_id: str) -> dict[str, Any]:
        clean_id = (channel_id or "").strip()
        if not clean_id:
            raise ValueError("Discord channel_id is required")
        return self._request_json("GET", f"/channels/{clean_id}")

    def _post_forum_thread(
        self,
        channel_id: str,
        title: str,
        chunks: list[str],
    ) -> dict[str, Any]:
        thread_resp = self._request_json(
            "POST",
            f"/channels/{channel_id}/threads",
            {"name": title[:100], "message": {"content": chunks[0]}},
        )
        thread_id = str(thread_resp.get("id") or "")
        if not thread_id:
            raise DiscordError(f"Discord forum thread creation returned no id for channel {channel_id}")
        for follow_up in chunks[1:]:
            self._request_json("POST", f"/channels/{thread_id}/messages", {"content": follow_up})
        return {"mode": "forum", "thread_id": thread_id, "chunk_count": len(chunks)}

    def _post_text_messages(self, channel_id: str, chunks: list[str]) -> dict[str, Any]:
        message_ids: list[str] = []
        for chunk in chunks:
            resp = self._request_json("POST", f"/channels/{channel_id}/messages", {"content": chunk})
            message_ids.append(str(resp.get("id") or ""))
        return {"mode": "text", "message_ids": message_ids, "chunk_count": len(chunks)}

    def post_to_channel(
        self,
        channel_id: str,
        content: str,
        *,
        title: str | None = None,
        limit: int = DEFAULT_CHUNK_LIMIT,
    ) -> dict[str, Any]:
        clean_id = (channel_id or "").strip()
        if not clean_id:
            raise ValueError("Discord channel_id is required")
        chunks = chunk_markdown(content, limit=limit)
        if not chunks:
            raise ValueError("Cannot post empty content to Discord")
        channel = self.get_channel(clean_id)
        channel_type = int(channel.get("type", 0))
        if channel_type in FORUM_CHANNEL_TYPES:
            return self._post_forum_thread(clean_id, title or "Odin Ops Digest", chunks)
        return self._post_text_messages(clean_id, chunks)

    def send_failure_dm(self, user_id: str, job_name: str, error_text: str) -> dict[str, Any]:
        clean_uid = (user_id or "").strip()
        if not clean_uid:
            raise ValueError("DISCORD_USER_ID is required for failure DMs")
        dm_channel = self._request_json("POST", "/users/@me/channels", {"recipient_id": clean_uid})
        dm_id = str(dm_channel.get("id") or "")
        if not dm_id:
            raise DiscordError("Discord DM channel creation returned no id")
        snippet = error_text.strip().replace("\u2014", "-").replace("\u2013", "-")
        body = f"**[odin_ops] Job failed: `{job_name}`**\n```\n{snippet[:1500]}\n```"
        msg = self._request_json("POST", f"/channels/{dm_id}/messages", {"content": body})
        return {"dm_channel_id": dm_id, "message_id": str(msg.get("id") or "")}
