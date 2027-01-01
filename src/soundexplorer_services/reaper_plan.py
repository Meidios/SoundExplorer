"""Pure planning helpers shared by the desktop REAPER UI, MCP and Bridge."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping

SUPPORTED_EDITABLE_PARAMETERS = frozenset({"speed", "gain", "pan"})
RENDER_ONLY_PARAMETERS = frozenset({"eq", "loop", "fade", "reverse"})


def _item_bounds(item: Mapping[str, object]) -> tuple[float, float]:
    start = float(item.get("position", item.get("start", 0)))
    length = float(item.get("length", item.get("duration", 0)))
    if length <= 0:
        raise ValueError("Every REAPER layer item needs a positive length.")
    return start, start + length


def preview_boundaries(columns: Iterable[Mapping[str, object]], *, policy: str = "preview") -> dict:
    """Describe one common time boundary for a batch of layer columns.

    A preview uses the union of the item bounds so every layer remains
    audible.  ``pad`` applies that union to every item.  ``trim`` uses the
    common intersection and applies the same cut to every item.  The caller
    still owns the confirmation step, while this function remains pure and is
    shared by the desktop, MCP and bridge paths.
    """

    if policy not in {"preview", "trim", "pad", "reject"}:
        raise ValueError("Unknown boundary policy.")
    source = [dict(column, items=[dict(item) for item in column.get("items", ())]) for column in columns]
    if not source or any(not column["items"] for column in source):
        raise ValueError("Each REAPER column needs at least one layer item.")
    bounds = [[_item_bounds(item) for item in column["items"]] for column in source]
    union_left = min(start for column in bounds for start, _ in column)
    union_right = max(end for column in bounds for _, end in column)
    if policy == "trim":
        left = max(start for column in bounds for start, _ in column)
        right = min(end for column in bounds for _, end in column)
        if right <= left:
            raise ValueError("The layer items have no common audible overlap to trim.")
    else:
        left, right = union_left, union_right
    output = []
    requires_confirmation = False
    for index, (column, item_bounds) in enumerate(zip(source, bounds, strict=True)):
        items = []
        for item, (start, end) in zip(column["items"], item_bounds, strict=True):
            head_pad = max(0.0, start - left)
            tail_pad = max(0.0, right - end)
            trim_head = max(0.0, left - start)
            trim_tail = max(0.0, end - right)
            action = "keep"
            if policy == "trim" and (trim_head or trim_tail):
                action = "trim"
            elif policy in {"preview", "pad"} and (head_pad or tail_pad):
                action = "pad"
            elif policy == "reject" and (
                not math.isclose(start, left, abs_tol=1e-9) or not math.isclose(end, right, abs_tol=1e-9)
            ):
                action = "adjust"
            if action != "keep":
                requires_confirmation = True
            planned = dict(
                item,
                action=action,
                original_position=start,
                original_length=end - start,
                head_pad=head_pad,
                tail_pad=tail_pad,
                trim_head=trim_head,
                trim_tail=trim_tail,
            )
            if policy == "trim":
                planned["position"] = left
                planned["length"] = right - left
            elif policy == "pad":
                planned["position"] = left
                planned["length"] = right - left
            elif policy == "reject" and action != "keep":
                raise ValueError("The layer columns need trim or pad. Preview and confirm a boundary policy first.")
            items.append(planned)
        output.append(dict(column, index=index, items=items, start=left, end=right, length=right - left))
    return dict(
        start=left,
        end=right,
        length=right - left,
        union_start=union_left,
        union_end=union_right,
        columns=output,
        policy=policy,
        requires_confirmation=requires_confirmation,
    )


def transfer_capabilities(items: Iterable[Mapping[str, object]]) -> dict:
    """Report which editable parameters REAPER can receive natively."""

    unsupported = set()
    for item in items:
        if item.get("render_required"):
            unsupported.add("boundary padding")
        for key in RENDER_ONLY_PARAMETERS:
            value = item.get(key)
            if value not in (None, False, 0, "", (), [], {}):
                unsupported.add(key)
        processing = item.get("processing")
        if isinstance(processing, Mapping) and processing.get("bands"):
            unsupported.add("eq")
        if item.get("loop"):
            unsupported.add("loop")
    return dict(
        supported=sorted(SUPPORTED_EDITABLE_PARAMETERS),
        unsupported=sorted(unsupported),
        render_required=bool(unsupported),
    )


def transformed_length(frames: int, sample_rate: int, speed: float = 1.0) -> float:
    if frames <= 0 or sample_rate <= 0 or not math.isfinite(speed) or speed <= 0:
        raise ValueError("Invalid source duration or playback speed.")
    return frames / (sample_rate * speed)


def replace_preflight(selected: Iterable[Mapping[str, object]], replacements: Iterable[Mapping[str, object]]) -> list[dict]:
    """Match replacement proposals to the exact selected Item and Take IDs."""

    current = list(selected)
    requested = list(replacements)
    if len(current) != len(requested):
        raise ValueError("The selected Item count changed. Read REAPER again.")
    result = []
    for old, new in zip(current, requested, strict=True):
        if old.get("item_id") != new.get("item_id"):
            raise ValueError("A selected Item changed. Read REAPER again.")
        wanted_take = new.get("take_id")
        if wanted_take and old.get("take_id") != wanted_take:
            raise ValueError("A selected Take changed. Read REAPER again.")
        target_length = float(old.get("length", 0))
        source_length = float(new.get("source_length", new.get("length", 0)))
        if target_length <= 0 or source_length <= 0:
            raise ValueError("Replacement source and target need positive lengths.")
        boundary = str(new.get("boundary", "preserve"))
        if boundary not in {"preserve", "trim", "pad", "reject"}:
            raise ValueError("Unknown replacement boundary policy.")
        if boundary == "reject" and not math.isclose(target_length, source_length, abs_tol=1e-9):
            raise ValueError("Replacement length differs from the selected Item.")
        if boundary == "preserve":
            item_length = target_length
        elif boundary == "trim":
            item_length = min(target_length, source_length)
        elif boundary == "pad":
            item_length = max(target_length, source_length)
        else:
            item_length = target_length
        if item_length <= 0:
            raise ValueError("Replacement Item length must be positive.")
        length_delta = item_length - target_length
        padding_required = boundary == "pad" and source_length < item_length
        result.append(dict(new, item_id=old["item_id"], take_id=old.get("take_id"),
                           target_length=target_length, source_length=source_length,
                           item_length=item_length, length_delta=length_delta,
                           render_required=bool(new.get("render_required") or padding_required),
                           requires_confirmation=boundary in {"trim", "pad"} and
                           (not math.isclose(target_length, item_length, abs_tol=1e-9) or padding_required)))
    return result


__all__ = [
    "RENDER_ONLY_PARAMETERS",
    "SUPPORTED_EDITABLE_PARAMETERS",
    "preview_boundaries",
    "replace_preflight",
    "transfer_capabilities",
    "transformed_length",
]
