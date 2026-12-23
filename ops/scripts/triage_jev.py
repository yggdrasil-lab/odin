#!/usr/bin/env python3
"""triage_jev.py - TypeSafe Jev System One decision triage for topic-watch and price gates.

Evaluates high-volume candidates via Muninn LiteLLM router (agent-monitor and jev-decision)
routed through jev-shim, providing centralized observability and logging in Muninn UI.

Supports two evaluation modes:
  --mode materiality : Score (1-10) against section 3 watchlist rules.
  --mode price       : Boolean gating (sub-threshold, in-stock) from scraped text.

Supports two backends:
  --backend muninn   : (Default) Routes via Muninn LiteLLM router (http://muninn:4000/v1 or https://muninn.tienzo.net/v1).
  --backend direct   : Direct call to TypeSafe Jev endpoint (POST https://api.typesafe.ai/v1/systemone).

Falls back to pass-through heuristic if neither backend is reachable or provisioned.
"""

# ============================================================================
# 1. IMPORTS & CONSTANTS
# ============================================================================
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import os
import re
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple
import urllib.error
import urllib.request

DIRECT_JEV_ENDPOINT = "https://api.typesafe.ai/v1/systemone"
DEFAULT_DIRECT_MODEL = "jev-latest"

DEFAULT_MUNINN_INTERNAL = "http://muninn:4000/v1"
DEFAULT_MUNINN_EXTERNAL = "https://muninn.tienzo.net/v1"


# ============================================================================
# 2. DOMAIN MODELS (Pure Data - Zero I/O)
# ============================================================================
@dataclass(frozen=True)
class PriceTriageDecision:
    alert: bool
    sub_price: bool
    in_stock: bool
    latency_ms: float
    triage_backend: str
    confidence: float | None = None
    error: str | None = None
    reason: str | None = None

    def to_dict(self) -> Dict[str, Any]:
        if self.reason is not None:
            return {"alert": self.alert, "reason": self.reason}
        if self.error is not None:
            return {
                "alert": self.alert,
                "error": self.error,
                "triage_backend": self.triage_backend,
            }
        d: Dict[str, Any] = {
            "alert": self.alert,
            "sub_price": self.sub_price,
            "in_stock": self.in_stock,
            "latency_ms": self.latency_ms,
            "triage_backend": self.triage_backend,
        }
        if self.confidence is not None:
            d["confidence"] = self.confidence
        return d


@dataclass(frozen=True)
class MaterialityEvaluation:
    score: int
    is_material: bool
    noul_prob: float | None = None


# ============================================================================
# 3. GATEWAY / ADAPTER
# ============================================================================
class JevTriageGateway:
    """Encapsulates Muninn HTTP completions, direct TypeSafe Jev calls, env/key lookup, and file I/O."""

    def get_default_muninn_base_url(self) -> str:
        if os.environ.get("MUNINN_BASE_URL"):
            return os.environ["MUNINN_BASE_URL"].rstrip("/")
        if os.path.exists("/.dockerenv") or os.environ.get("CONTAINER"):
            return DEFAULT_MUNINN_INTERNAL
        return DEFAULT_MUNINN_EXTERNAL

    def resolve_muninn_api_key(self, override_key: Optional[str] = None) -> str:
        if override_key:
            return override_key
        for env_var in ("MUNINN_MASTER_KEY", "MUNINN_API_KEY", "LITELLM_MASTER_KEY", "OPENAI_API_KEY"):
            if os.environ.get(env_var):
                return os.environ[env_var]
        return ""

    def get_typesafe_api_key(self, override_key: Optional[str] = None) -> str:
        return override_key or os.environ.get("TYPESAFE_API_KEY", "").strip()

    def call_muninn_completion(
        self,
        model: str,
        messages: List[Dict[str, str]],
        base_url: str,
        api_key: str,
        timeout: float = 30.0,
    ) -> Tuple[str, float]:
        url = f"{base_url.rstrip('/')}/chat/completions"
        payload = {
            "model": model,
            "messages": messages,
        }
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "Hermes-TopicWatch/2.0",
            },
            method="POST",
        )
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                dur_ms = (time.time() - t0) * 1000.0
                data = json.loads(resp.read().decode("utf-8"))
                choices = data.get("choices", [])
                if not choices:
                    raise ValueError("Empty choices array in Muninn response")
                content = choices[0].get("message", {}).get("content", "").strip()
                return content, dur_ms
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Muninn HTTP {e.code}: {err_body}") from e
        except Exception as e:
            raise RuntimeError(f"Muninn connection error: {e}") from e

    def call_direct_jev(
        self,
        state: str,
        questions: Dict[str, Any],
        api_key: str,
        model: str = DEFAULT_DIRECT_MODEL,
        timeout: float = 15.0,
    ) -> Dict[str, Any]:
        payload = {
            "model": model,
            "state": state,
            "questions": questions,
        }
        req = urllib.request.Request(
            DIRECT_JEV_ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {api_key}",
                "User-Agent": "Hermes-TopicWatch/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            err_body = e.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Jev API HTTP {e.code}: {err_body}") from e
        except Exception as e:
            raise RuntimeError(f"Jev API connection error: {e}") from e

    def read_input(self, input_path: Optional[str]) -> str:
        if input_path and os.path.exists(input_path):
            with open(input_path, "r", encoding="utf-8") as f:
                return f.read()
        if not sys.stdin.isatty():
            return sys.stdin.read()
        return ""

    def write_output(self, output_path: str, content: str) -> None:
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(content)

    def log_warning(self, message: str) -> None:
        sys.stderr.write(message)


# ============================================================================
# 4. PURE BUSINESS LOGIC & EVALUATORS (Zero I/O, Zero Print)
# ============================================================================
def get_default_muninn_base_url(gateway: JevTriageGateway | None = None) -> str:
    """Detects appropriate default Muninn URL depending on runtime environment."""
    gw = gateway or JevTriageGateway()
    return gw.get_default_muninn_base_url()


def call_muninn_completion(
    model: str,
    messages: List[Dict[str, str]],
    base_url: str,
    api_key: str,
    timeout: float = 30.0,
    gateway: JevTriageGateway | None = None,
) -> Tuple[str, float]:
    """Sends a chat completion request to Muninn router and returns assistant text and latency."""
    gw = gateway or JevTriageGateway()
    return gw.call_muninn_completion(model, messages, base_url, api_key, timeout=timeout)


def call_direct_jev(
    state: str,
    questions: Dict[str, Any],
    api_key: str,
    model: str = DEFAULT_DIRECT_MODEL,
    timeout: float = 15.0,
    gateway: JevTriageGateway | None = None,
) -> Dict[str, Any]:
    """Sends raw state and questions payload to TypeSafe System One directly."""
    gw = gateway or JevTriageGateway()
    return gw.call_direct_jev(state, questions, api_key, model=model, timeout=timeout)


def normalize_snippet(item: Dict[str, Any]) -> str:
    """Normalizes heterogeneous candidate text schemas into unified string."""
    snippet = item.get("snippet") or item.get("content") or item.get("description")
    if not snippet and "body" in item:
        body = item["body"]
        snippet = "\n".join(body) if isinstance(body, list) else str(body)
    return snippet or ""


def parse_muninn_materiality_response(content: str, min_score: int = 7) -> MaterialityEvaluation:
    score = 1
    is_material = False
    try:
        parsed = json.loads(content)
        if isinstance(parsed, dict):
            score = int(parsed.get("materiality_score", 1))
            is_material = str(parsed.get("is_material", "false")).lower() == "true"
        else:
            score_match = re.search(r"\b([1-9]|10)\b", content)
            score = int(score_match.group(1)) if score_match else (10 if "10" in content else 1)
            is_material = score >= min_score
    except Exception:
        score_match = re.search(r"\b([1-9]|10)\b", content)
        score = int(score_match.group(1)) if score_match else (10 if "10" in content else 1)
        is_material = score >= min_score
    return MaterialityEvaluation(score=score, is_material=is_material)


def parse_muninn_price_response(content: str) -> Tuple[bool, bool]:
    sub_price = False
    in_stock = False
    try:
        parsed = json.loads(content)
        if isinstance(parsed, dict):
            sub_price = str(parsed.get("price_sub_threshold", "false")).lower() == "true"
            in_stock = str(parsed.get("is_in_stock", "false")).lower() == "true"
        else:
            sub_price = "true" in content.lower()
            in_stock = sub_price
    except Exception:
        sub_price = "true" in content.lower()
        in_stock = sub_price
    return sub_price, in_stock


def triage_materiality_muninn(
    items: List[Dict[str, Any]],
    rules: str,
    base_url: str,
    api_key: str,
    min_score: int = 7,
    gateway: JevTriageGateway | None = None,
) -> List[Dict[str, Any]]:
    """Evaluates candidates using Muninn jev-decision multi-question batching concurrently."""
    if not items:
        return []
    gw = gateway or JevTriageGateway()

    schema = {
        "questions": {
            "materiality_score": {
                "type": "score",
                "criteria": [
                    "Noise, beginner tutorial, advertisement, or low-relevance marketing",
                    "Minor patch or routine documentation change",
                    "Notable feature or architectural update",
                    "Critical release, benchmark, major breaking change, or security CVE advisory",
                ],
            },
            "is_material": {
                "type": "noul",
                "instructions": f"True if this candidate meets the watchlist materiality rules; False if fluff or beginner tutorial. Rules: {rules}",
            },
        }
    }
    system_prompt = (
        f"Evaluate candidate materiality score and gate against watchlist rules:\n"
        f"```json\n{json.dumps(schema)}\n```"
    )

    def _eval_item(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        title = item.get("title", "")
        snippet = normalize_snippet(item)
        user_prompt = f"Title: {title}\nSnippet: {snippet}"

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]

        try:
            content, dur_ms = gw.call_muninn_completion("jev-decision", messages, base_url, api_key)
            ev = parse_muninn_materiality_response(content, min_score=min_score)

            item["jev_score"] = ev.score
            item["jev_material"] = ev.is_material and ev.score >= min_score
            item["jev_latency_ms"] = round(dur_ms, 1)
            item["triage_backend"] = "muninn/jev-decision"

            if ev.is_material and ev.score >= min_score:
                return item
            return None
        except Exception as e:
            gw.log_warning(f"[triage_jev] Warning evaluating '{title}' via Muninn: {e}; keeping as fallback.\n")
            item["jev_error"] = str(e)
            return item

    workers = min(len(items), 5)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(_eval_item, items))

    return [it for it in results if it is not None]


def triage_materiality_direct(
    items: List[Dict[str, Any]],
    rules: str,
    api_key: str,
    min_score: int = 7,
    gateway: JevTriageGateway | None = None,
) -> List[Dict[str, Any]]:
    """Evaluates candidates directly against TypeSafe Jev System One."""
    gw = gateway or JevTriageGateway()
    if not api_key:
        gw.log_warning("[triage_jev] Warning: TYPESAFE_API_KEY not set; passing items through.\n")
        return items

    if not items:
        return []

    def _eval_item(item: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        title = item.get("title", "")
        snippet = normalize_snippet(item)
        state = f"Title: {title}\nSnippet: {snippet}\nRules: {rules}"
        questions = {
            "materiality_score": {
                "type": "score",
                "criteria": [
                    "Noise, beginner tutorial, advertisement, or low-relevance marketing",
                    "Minor patch or routine documentation change",
                    "Notable feature or architectural update",
                    "Critical release, benchmark, major breaking change, or security CVE advisory",
                ],
            },
            "is_material": {
                "type": "noul",
                "instructions": f"True if this candidate meets the watchlist materiality rules; False if fluff or beginner tutorial. Rules: {rules}",
            },
        }
        try:
            t0 = time.time()
            res = gw.call_direct_jev(state, questions, api_key)
            dur_ms = (time.time() - t0) * 1000.0
            answers = res.get("answers", {})

            score_obj = answers.get("materiality_score", {})
            raw_score = score_obj.get("score", 0.0)
            score = int(round(1 + (raw_score / 3.0) * 9))

            noul_obj = answers.get("is_material", {})
            noul_prob = noul_obj.get("noul", 0.5)
            is_material = noul_prob >= 0.5

            item["jev_score"] = score
            item["jev_material_prob"] = noul_prob
            item["jev_latency_ms"] = round(dur_ms, 1)
            item["triage_backend"] = "direct/typesafe"

            is_ambiguous = (0.40 <= noul_prob <= 0.60) and (score >= min_score - 1)
            if (is_material and score >= min_score) or is_ambiguous:
                return item
            return None
        except Exception as e:
            gw.log_warning(f"[triage_jev] Error evaluating item '{title}': {e}; keeping as fallback.\n")
            return item

    workers = min(len(items), 5)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(_eval_item, items))

    return [it for it in results if it is not None]


def triage_price_muninn(
    product_text: str,
    threshold: float,
    base_url: str,
    api_key: str,
    gateway: JevTriageGateway | None = None,
) -> Dict[str, Any]:
    """Evaluates product price and stock availability using Muninn jev-decision multi-question batching."""
    gw = gateway or JevTriageGateway()
    schema = {
        "questions": {
            "price_sub_threshold": {
                "type": "noul",
                "instructions": f"True if current available purchase price is strictly below ${threshold:.2f} AUD; False otherwise",
            },
            "is_in_stock": {
                "type": "noul",
                "instructions": "True if item is in stock and available for purchase right now; False if out of stock or unavailable",
            },
        }
    }
    system_prompt = (
        f"Evaluate product price threshold (sub-${threshold:.2f} AUD) and stock availability:\n"
        f"```json\n{json.dumps(schema)}\n```"
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"Product Page Text:\n{product_text}"},
    ]
    try:
        content, dur_ms = gw.call_muninn_completion("jev-decision", messages, base_url, api_key)
        sub_price, in_stock = parse_muninn_price_response(content)
        is_triggered = sub_price and in_stock
        return PriceTriageDecision(
            alert=is_triggered,
            sub_price=sub_price,
            in_stock=in_stock,
            latency_ms=round(dur_ms, 1),
            triage_backend="muninn/jev-decision",
        ).to_dict()
    except Exception as e:
        gw.log_warning(f"[triage_jev] Error in price triage via Muninn: {e}\n")
        return PriceTriageDecision(
            alert=False,
            sub_price=False,
            in_stock=False,
            latency_ms=0.0,
            triage_backend="muninn/error",
            error=str(e),
        ).to_dict()


def synthesize_digest_muninn(
    items: List[Dict[str, Any]],
    rules: str,
    base_url: str,
    api_key: str,
    gateway: JevTriageGateway | None = None,
) -> Optional[str]:
    """Synthesizes filtered material candidates into a concise markdown digest via Muninn app-synthesize."""
    if not items:
        return None
    gw = gateway or JevTriageGateway()
    compact_items = [
        {
            "title": it.get("title", ""),
            "url": it.get("url") or it.get("html_url") or "",
            "score": it.get("jev_score"),
            "snippet": normalize_snippet(it)[:300],
        }
        for it in items[:15]
    ]
    messages = [
        {
            "role": "system",
            "content": (
                "You are a concise engineering digest synthesizer. Summarize the following filtered "
                "high-materiality items into crisp markdown bullet points with links and technical impact. "
                f"Watchlist context: {rules}. Use standard ASCII hyphens only (no em/en dashes)."
            ),
        },
        {"role": "user", "content": json.dumps(compact_items, indent=2)},
    ]
    try:
        content, _ = gw.call_muninn_completion("app-synthesize", messages, base_url, api_key, timeout=30.0)
        return content
    except Exception as e:
        gw.log_warning(f"[triage_jev] Warning: app-synthesize failed ({e}).\n")
        return None


def triage_price_direct(
    product_text: str,
    threshold: float,
    api_key: str,
    gateway: JevTriageGateway | None = None,
) -> Dict[str, Any]:
    """Evaluates product price and stock availability directly against TypeSafe Jev."""
    gw = gateway or JevTriageGateway()
    if not api_key:
        gw.log_warning("[triage_jev] Warning: TYPESAFE_API_KEY not set; returning unverified state.\n")
        return PriceTriageDecision(
            alert=False,
            sub_price=False,
            in_stock=False,
            latency_ms=0.0,
            triage_backend="direct/typesafe",
            reason="no_api_key",
        ).to_dict()

    state = f"Product Page Text: {product_text}\nTarget Threshold: Sub-${threshold:.2f} AUD in stock"
    questions = {
        "price_sub_threshold": {
            "type": "noul",
            "instructions": f"True if current available purchase price is strictly below ${threshold:.2f} AUD; False otherwise",
        },
        "is_in_stock": {
            "type": "noul",
            "instructions": "True if item is in stock and available for purchase right now; False if out of stock or unavailable",
        },
    }
    t0 = time.time()
    res = gw.call_direct_jev(state, questions, api_key)
    dur_ms = (time.time() - t0) * 1000.0
    answers = res.get("answers", {})
    sub_price_prob = answers.get("price_sub_threshold", {}).get("noul", 0.0)
    in_stock_prob = answers.get("is_in_stock", {}).get("noul", 0.0)
    sub_price = sub_price_prob >= 0.75
    in_stock = in_stock_prob >= 0.75
    price_conf = min(sub_price_prob, in_stock_prob)

    trigger = (sub_price is True) and (in_stock is True) and (price_conf >= 0.80)
    return PriceTriageDecision(
        alert=trigger,
        sub_price=sub_price,
        in_stock=in_stock,
        confidence=price_conf,
        latency_ms=round(dur_ms, 1),
        triage_backend="direct/typesafe",
    ).to_dict()


def _resolve_muninn_api_key(
    override_key: Optional[str] = None,
    gateway: JevTriageGateway | None = None,
) -> str:
    """Resolves Muninn API key from CLI override, environment, or host .env."""
    gw = gateway or JevTriageGateway()
    return gw.resolve_muninn_api_key(override_key)


def extract_candidate_items(raw_input: str) -> List[Dict[str, Any]]:
    payload = json.loads(raw_input) if raw_input.strip() else []
    if isinstance(payload, dict):
        return payload.get("releases") or payload.get("results") or payload.get("items") or [payload]
    if isinstance(payload, list):
        return payload
    return []


# ============================================================================
# 5. PRESENTATION & CLI ENTRYPOINT
# ============================================================================
def main(
    argv: Sequence[str] | None = None,
    gateway: JevTriageGateway | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="TypeSafe Jev Decision Triage Runner (via Muninn)")
    parser.add_argument("--mode", choices=["materiality", "price"], required=True)
    parser.add_argument("--input", "--candidates", dest="input", help="Input JSON file (or stdin if omitted)")
    parser.add_argument("--output", help="Output JSON file (stdout if omitted)")
    parser.add_argument(
        "--rules",
        default="Focus on breaking changes, major releases, and benchmarks. Drop beginner tutorials.",
    )
    parser.add_argument("--threshold", type=float, default=600.0)
    parser.add_argument("--min-score", type=int, default=7)
    parser.add_argument("--backend", choices=["muninn", "direct"], default="muninn")
    parser.add_argument(
        "--synthesize",
        action="store_true",
        help="Pre-synthesize markdown digest via Muninn app-synthesize",
    )
    parser.add_argument("--base-url", help="Override Muninn base URL")
    parser.add_argument("--api-key", help="Override Muninn master key or Typesafe key")
    args = parser.parse_args(argv)

    gw = gateway or JevTriageGateway()
    raw_input = gw.read_input(args.input)

    if args.backend == "muninn":
        base_url = args.base_url or gw.get_default_muninn_base_url()
        api_key = gw.resolve_muninn_api_key(args.api_key)
    else:
        base_url = ""
        api_key = gw.get_typesafe_api_key(args.api_key)

    result_payload: Any = {}

    if args.mode == "materiality":
        items = extract_candidate_items(raw_input)
        if args.backend == "muninn":
            filtered = triage_materiality_muninn(
                items,
                args.rules,
                base_url,
                api_key,
                min_score=args.min_score,
                gateway=gw,
            )
        else:
            filtered = triage_materiality_direct(
                items,
                args.rules,
                api_key,
                min_score=args.min_score,
                gateway=gw,
            )

        result_payload = {"count": len(filtered), "items": filtered}
        if args.synthesize and filtered:
            synth_url = base_url or gw.get_default_muninn_base_url()
            synth_key = gw.resolve_muninn_api_key(args.api_key)
            if synth_key:
                digest = synthesize_digest_muninn(filtered, args.rules, synth_url, synth_key, gateway=gw)
                if digest:
                    result_payload["synthesis"] = digest

    elif args.mode == "price":
        if args.backend == "muninn":
            result_payload = triage_price_muninn(raw_input, args.threshold, base_url, api_key, gateway=gw)
        else:
            result_payload = triage_price_direct(raw_input, args.threshold, api_key, gateway=gw)

    formatted_json = json.dumps(result_payload, indent=2)
    if args.output:
        gw.write_output(args.output, formatted_json + "\n")
    else:
        print(formatted_json)
    return 0


if __name__ == "__main__":
    main()
