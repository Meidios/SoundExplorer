"""Serializable plans for the CREATE quick-composition workflow."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from .layers import MODES

VERSION = 1
MIN_LAYERS = 2
MAX_LAYERS = 8
MAX_VARIATIONS = 128


def _integer(value: Any, name: str, low: int, high: int) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid {name}.") from exc
    if not low <= result <= high:
        raise ValueError(f"{name} must be between {low} and {high}.")
    return result


def _pool(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("Invalid layer pool.")
    result = dict(value)
    result.setdefault("kind", "Same file Take")
    result.setdefault("duration", 0)
    result.setdefault("level", 0)
    result.setdefault("text", "")
    return result


def make_recipe(
    name: str,
    items: Sequence[Mapping[str, Any]],
    pools: Sequence[Mapping[str, Any]],
    *,
    count: int = 8,
    seed: int = 1,
    mode: str = MODES[3],
    unique: bool = True,
    duration: int = 0,
    query: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a JSON-safe CREATE recipe from source clips and layer bindings."""
    label = str(name).strip()
    if not label:
        raise ValueError("Enter a name.")
    if not MIN_LAYERS <= len(items) <= MAX_LAYERS:
        raise ValueError(f"Choose {MIN_LAYERS} to {MAX_LAYERS} source clips.")
    if len(pools) != len(items):
        raise ValueError("Every source clip needs one layer pool.")
    if mode not in MODES:
        raise ValueError("Choose a valid variation mode.")
    source_items = [dict(item) for item in items]
    for item in source_items:
        if not item.get("path") or not all(key in item for key in ("start", "end", "anchor", "rate", "frames")):
            raise ValueError("A source clip is missing its source-frame bounds.")
        # This field is a CREATE preflight marker. The Layers editor owns the
        # live version used by the renderer and creates a fresh one on reopen.
        item.setdefault("create_source_version", item.get("version"))
        item.pop("version", None)
    return {
        "version": VERSION,
        "name": label,
        "items": source_items,
        "pools": [_pool(pool) for pool in pools],
        "count": _integer(count, "variation count", 1, MAX_VARIATIONS),
        "seed": _integer(seed, "seed", 0, 2**31 - 1),
        "mode": mode,
        "unique": bool(unique),
        "duration": _integer(duration, "duration limit", 0, 1000),
        "query": dict(query) if query else None,
    }


def validate_recipe(recipe: Mapping[str, Any]) -> dict[str, Any]:
    """Validate persisted data before it reaches the audio or Qt layers."""
    if not isinstance(recipe, Mapping) or int(recipe.get("version", 0)) != VERSION:
        raise ValueError("Unsupported Create recipe.")
    items = recipe.get("items")
    pools = recipe.get("pools")
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        raise ValueError("Create recipe has no source clips.")
    if not isinstance(pools, Sequence) or isinstance(pools, (str, bytes)):
        raise ValueError("Create recipe has no layer pools.")
    return make_recipe(
        str(recipe.get("name", "Create")), items, pools,
        count=recipe.get("count", 8), seed=recipe.get("seed", 1),
        mode=str(recipe.get("mode", MODES[3])), unique=bool(recipe.get("unique", True)),
        duration=recipe.get("duration", 0), query=recipe.get("query"),
    )
