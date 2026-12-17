import asyncio
import os
import re
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, Optional, Tuple

# Preços oficiais OpenAI (USD por 1M tokens) - Standard Tier
MODEL_PRICING_PER_1M: Dict[str, Tuple[Decimal, Decimal, Decimal]] = {
    "gpt-5-nano": (Decimal("0.05"), Decimal("0.005"), Decimal("0.40")),
    "gpt-4.1-nano": (Decimal("0.10"), Decimal("0.025"), Decimal("0.40")),
    "gpt-5.4-nano": (Decimal("0.20"), Decimal("0.02"), Decimal("1.25")),
    "gpt-4o-mini": (Decimal("0.15"), Decimal("0.075"), Decimal("0.60")),
    "gpt-5-mini": (Decimal("0.25"), Decimal("0.025"), Decimal("2.00")),
    "gpt-4.1-mini": (Decimal("0.40"), Decimal("0.10"), Decimal("1.60")),
    "gpt-4.1": (Decimal("2.00"), Decimal("0.50"), Decimal("8.00")),
    "gpt-4o": (Decimal("2.50"), Decimal("1.25"), Decimal("10.00")),
    "gpt-4o-2024-05-13": (Decimal("5.00"), Decimal("5.00"), Decimal("15.00")),
    "o3-mini": (Decimal("1.10"), Decimal("0.275"), Decimal("4.40")),
    "o4-mini": (Decimal("1.10"), Decimal("0.275"), Decimal("4.40")),
    "gpt-5": (Decimal("1.25"), Decimal("0.125"), Decimal("10.00")),
    "gpt-5.4": (Decimal("2.50"), Decimal("0.25"), Decimal("15.00")),
}

_ONE_MILLION = Decimal("1000000")
_QUANT = Decimal("0.00000001")
_SNAPSHOT_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")


def resolve_model_pricing(model_name: str) -> Tuple[Decimal, Decimal, Decimal]:
    if not model_name:
        return (Decimal("0"), Decimal("0"), Decimal("0"))
    key = model_name.strip()
    if key in MODEL_PRICING_PER_1M:
        return MODEL_PRICING_PER_1M[key]
    base = _SNAPSHOT_RE.sub("", key)
    if base in MODEL_PRICING_PER_1M:
        return MODEL_PRICING_PER_1M[base]
    return (Decimal("0"), Decimal("0"), Decimal("0"))


def calculate_openai_cost_usd(
    model_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    cached_tokens: int = 0,
) -> float:
    p_in, p_cached, p_out = resolve_model_pricing(model_name)
    uncached_in = max(0, int(prompt_tokens or 0) - int(cached_tokens or 0))
    cached_in = max(0, int(cached_tokens or 0))
    out_tok = max(0, int(completion_tokens or 0))

    cost = (
        Decimal(uncached_in) * p_in
        + Decimal(cached_in) * p_cached
        + Decimal(out_tok) * p_out
    ) / _ONE_MILLION
    return float(cost.quantize(_QUANT, rounding=ROUND_HALF_UP))


def extract_usage_from_response(response: Any, fallback_model: str = "") -> Dict[str, Any]:
    usage = getattr(response, "usage", None)
    effective_model = getattr(response, "model", None) or fallback_model or "unknown"
    prompt_tokens = int(getattr(usage, "prompt_tokens", 0) or 0) if usage else 0
    completion_tokens = int(getattr(usage, "completion_tokens", 0) or 0) if usage else 0
    details = getattr(usage, "prompt_tokens_details", None) if usage else None
    cached_tokens = int(getattr(details, "cached_tokens", 0) or 0) if details else 0
    request_id = getattr(response, "_request_id", None)
    cost_usd = calculate_openai_cost_usd(
        effective_model, prompt_tokens, completion_tokens, cached_tokens
    )
    return {
        "model": effective_model,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cached_tokens": cached_tokens,
        "cost_usd": cost_usd,
        "openai_request_id": request_id,
    }


def merge_usage(acc: Optional[Dict[str, Any]], item: Dict[str, Any]) -> Dict[str, Any]:
    if not acc:
        return dict(item)
    return {
        "model": item.get("model") or acc.get("model") or "unknown",
        "prompt_tokens": int(acc.get("prompt_tokens", 0)) + int(item.get("prompt_tokens", 0)),
        "completion_tokens": int(acc.get("completion_tokens", 0)) + int(item.get("completion_tokens", 0)),
        "cached_tokens": int(acc.get("cached_tokens", 0)) + int(item.get("cached_tokens", 0)),
        "cost_usd": round(float(acc.get("cost_usd", 0.0)) + float(item.get("cost_usd", 0.0)), 8),
        "openai_request_id": item.get("openai_request_id") or acc.get("openai_request_id"),
    }


async def record_ledger_usage_async(
    master_supabase: Any,
    client_id: Optional[str],
    service_name: str,
    operation: str,
    usage: Dict[str, Any],
    channel: Optional[str] = None,
    execution_id: Optional[str] = None,
    step_id: Optional[str] = None,
    requested_model: Optional[str] = None,
) -> None:
    if not master_supabase or not usage:
        return
    try:
        row = {
            "client_id": str(client_id or "internal"),
            "service_name": service_name,
            "operation": operation,
            "channel": channel,
            "execution_id": str(execution_id) if execution_id else None,
            "step_id": str(step_id) if step_id else None,
            "requested_model": requested_model,
            "model": usage.get("model") or requested_model or "unknown",
            "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
            "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
            "cached_tokens": int(usage.get("cached_tokens", 0) or 0),
            "cost_usd": float(usage.get("cost_usd", 0.0) or 0.0),
            "openai_request_id": usage.get("openai_request_id"),
        }
        await asyncio.to_thread(
            lambda: master_supabase.table("openai_usage_ledger").insert(row).execute()
        )
    except Exception as err:
        print(f"[OpenAI Ledger Warning] Falha ao gravar uso no Master: {err}")
