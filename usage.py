"""Claude API usage and cost: every call's tokens are recorded with what it was for and whose
request it was, so spend can be checked per feature (GET /api/usage)."""

import logging
from contextvars import ContextVar

import db

logger = logging.getLogger("dietician.usage")

# Set by auth.require_auth for the request (background tasks inherit it when created).
current_user: ContextVar[str] = ContextVar("current_user", default="")

# US$ per million tokens: input, output. Cache writes (5 min) cost 1.25x input, cache reads 0.1x.
PRICES = {
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-sonnet-5-6": (2.0, 10.0),
    "claude-opus-5-6": (4.0, 20.0),
    "claude-haiku-5-5": (0.10, 0.50),
}


def cost(model, u):
    """Dollar cost of one reply's usage block. Unknown models are priced as Sonnet."""
    inp, out = PRICES.get(model, PRICES["claude-sonnet-5-5"])
    return (u.get("input_tokens", 0) * inp
            + (u.get("cache_creation_input_tokens") or 0) * inp * 1.25
            + (u.get("cache_read_input_tokens") or 0) * inp * 0.1
            + u.get("output_tokens", 0) * out) / 1_000_000


def record(purpose, model, data):
    """Store one call's usage. Never lets a logging problem break the call."""
    try:
        u = data.get("usage") or {}
        c = cost(model, u)
        row = {"user_id": current_user.get(), "purpose": purpose, "model": model,
               "input_tokens": u.get("input_tokens", 0), "output_tokens": u.get("output_tokens", 0),
               "cache_write_tokens": u.get("cache_creation_input_tokens") or 0,
               "cache_read_tokens": u.get("cache_read_input_tokens") or 0,
               "cost": round(c, 6), "stop_reason": data.get("stop_reason") or ""}
        db.add_api_usage(row)
        logger.info("Claude %s: in %d (cache write %d, read %d), out %d, $%.4f", purpose, row["input_tokens"],
                    row["cache_write_tokens"], row["cache_read_tokens"], row["output_tokens"], c)
    except Exception:
        logger.exception("recording API usage failed")


def summary(user_id, days=30):
    """This user's spend over the last `days` days, by feature, plus what caching saved."""
    rows = db.get_api_usage(user_id, days)
    by = {}
    for r in rows:
        p = by.setdefault(r["purpose"], {"purpose": r["purpose"], "calls": 0, "cost": 0.0, "input_tokens": 0,
                                         "output_tokens": 0, "cache_read_tokens": 0, "saved": 0.0})
        p["calls"] += 1
        p["cost"] += r["cost"]
        p["input_tokens"] += r["input_tokens"] + r["cache_write_tokens"] + r["cache_read_tokens"]
        p["output_tokens"] += r["output_tokens"]
        p["cache_read_tokens"] += r["cache_read_tokens"]
        inp = PRICES.get(r["model"], PRICES["claude-sonnet-5-5"])[0]
        # Saved vs. sending every token uncached (reads at 0.1x minus the 0.25x write premium).
        p["saved"] += (r["cache_read_tokens"] * 0.9 - r["cache_write_tokens"] * 0.25) * inp / 1_000_000
    features = sorted(by.values(), key=lambda p: -p["cost"])
    for p in features:
        p["cost"], p["saved"] = round(p["cost"], 4), round(p["saved"], 4)
    total = round(sum(p["cost"] for p in features), 4)
    return {"days": days, "total_cost": total, "calls": sum(p["calls"] for p in features),
            "saved_by_cache": round(sum(p["saved"] for p in features), 4), "features": features}
