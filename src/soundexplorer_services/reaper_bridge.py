"""One-shot REAPER requests. A published write is never automatically replayed."""

import math
import os
import tempfile
import time
from pathlib import Path
from threading import Lock
from urllib.parse import quote, unquote

import numpy as np
import soundfile as sf

from soundexplorer_core.clips import AudioClip, RequestError, handle
from soundexplorer_services.reaper_plan import (
    preview_boundaries,
    replace_preflight,
    transfer_capabilities,
    transformed_length,
)

from .transfer_files import publish_new

_writes = Lock()


def encode(rows):
    return "".join("\t".join(quote(str(v), safe="") for v in row) + "\n" for row in rows)


def receipt(root, key):
    path = root / (key + ".res")
    if not path.exists():
        return None
    if path.stat().st_size > 4_000_000:
        raise RequestError("REAPER reply too large.")
    rows = [[unquote(v) for v in line.split("\t")] for line in path.read_text(encoding="ascii").splitlines()]
    head, *body = rows
    if head[0] == "context":
        state = dict(
            project_id=head[1],
            project_name=head[2],
            version=int(head[3]),
            cursor=float(head[4]),
            time_selection=[float(head[5]), float(head[6])],
            tracks=[],
            markers=[],
            selected_items=[],
        )
        for row in body:
            if row == ["feature", "stems"]:
                state["stems"] = True
            if row[0] == "track":
                state["tracks"].append(dict(track_id=row[1], name=row[2], selected=row[3] == "1", channels=int(row[4])))
            elif row[0] == "marker":
                state["markers"].append(
                    dict(
                        marker_id=int(row[1]),
                        name=row[2],
                        position=float(row[3]),
                        end=float(row[4]),
                        region=row[5] == "1",
                    )
                )
            elif row[0] == "item":
                if len(row) >= 9:
                    state["selected_items"].append(
                        dict(
                            item_id=row[1], take_id=row[2], track_id=row[3], position=float(row[4]),
                            length=float(row[5]), snap_offset=float(row[6]), fade_in=float(row[7]),
                            fade_out=float(row[8]),
                        )
                    )
                else:
                    state["selected_items"].append(
                        dict(item_id=row[1], take_id="", track_id=row[2], position=float(row[3]), length=float(row[4]))
                    )
        return state
    if head[0] not in ("success", "partial", "rejected"):
        raise RequestError("Invalid REAPER receipt. Check the project.")
    items = []
    created = {}
    for r in body:
        if r[0] == "created":
            created[r[1]] = r[2]
        if r[0] == "placed":
            items.append(
                dict(
                    clip_id=r[1], track_id=r[2], item_id=r[3], take_id=r[4], position=float(r[5]),
                    length=float(r[6]), source_offset=float(r[7]), snap_offset=float(r[8]), source_verified=r[9] == "1",
                )
            )
        elif r[0] == "replaced":
            items.append(
                dict(
                    clip_id=r[1], item_id=r[2], take_id=r[3], position=float(r[4]), length=float(r[5]),
                    source_offset=float(r[6]), source_verified=r[7] == "1",
                )
            )
    return dict(
        status=head[0],
        message=head[1],
        **({"created": created} if created else {}),
        items=items,
    )


def request(session, root, key, rows, timeout=6):
    root.mkdir(exist_ok=True, parents=True)
    tmp = root / (key + ".tmp")
    payload = encode(rows)
    if len(payload) > 512 * 1024:
        raise RequestError("Batch too large. Split it into smaller transfers.")
    with tmp.open("x", encoding="ascii", newline="\n") as f:
        f.write(payload)
    try:
        session.check()
        # The script claims this unique name by rename before inspecting the command.
        tmp.rename(root / (key + ".req"))
    finally:
        tmp.unlink(missing_ok=True)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = receipt(root, key)
        if result is not None:
            # Context contains project metadata. Never keep it as a history log.
            if key.startswith("read_"):
                (root / (key + ".res")).unlink(missing_ok=True)
            return result
        if session.cancel.wait(0.04):
            raise InterruptedError
    if key.startswith("read_"):
        (root / (key + ".req")).unlink(missing_ok=True)
    return None


def context(session, root):
    result = request(session, root, handle("read"), [["context", int(time.time()) + 4]], 3)
    if not result or "project_id" not in result:
        raise RequestError("REAPER Bridge offline. Install the Bridge in Settings > Integrations and restart REAPER.")
    return result


def prepare_stems(session, batch, state):
    """Desktop-only placement of processed, aligned stems. No project edits here."""
    if not state.get("stems"):
        raise RequestError("Update the SoundExplorer Bridge in Settings > Integrations and restart REAPER.")
    session.libraries = {"desktop": "local"}
    tracks = state["tracks"]
    targets = [track for track in tracks if track["selected"]]
    if len(targets) == 1:
        targets = tracks[tracks.index(targets[0]):]
    width = max(t["lane"] for t in batch) + 1
    if width > 8 or len(batch) > 129 * 8:
        raise RequestError("Too many stems.")
    new_tracks = max(0, width - len(targets))
    targets = targets[:width] + [dict(track_id=f"new:{i + 1}", name=f"L{len(targets) + i + 1}", channels=2)
                                 for i in range(new_tracks)]
    cursor = state["cursor"]
    items = []
    for take in batch:
        session.check()
        asset = session.register("local", dict(path=take["path"]))
        asset.check()
        track = targets[take["lane"]]
        if track["channels"] < take["channels"]:
            raise RequestError("Source exceeds target channel count. Choose a wider track.")
        clip = AudioClip(handle("clip"), asset.id, 0, take["end"], take["anchor"], take["rate"],
                         take["channels"], take["label"], 1)
        session.clips[clip.clip_id] = clip
        if items and take["column"] != items[-1]["column"]:
            cursor += items[-1]["length"]
        items.append(dict(clip_id=clip.clip_id, revision=1, name=clip.label, column=take["column"],
                          track_id=track["track_id"], track_name=track["name"], position=cursor,
                          length=clip.end_frame / clip.sample_rate, snap_offset=clip.anchor_frame / clip.sample_rate,
                          source_offset=0))
    plan = dict(plan_id=handle("plan"), project_id=state["project_id"], project_name=state["project_name"],
                version=state["version"], mode="stems", source_mode="reference", status="prepared",
                items=items, new_tracks=new_tracks, track_count=width)
    session.plans[plan["plan_id"]] = dict(plan=plan, result=plan, created=time.monotonic())
    return plan


def prepare(session, p, state):
    if p.project_id != state["project_id"]:
        raise RequestError("Active project changed.")
    tracks = {t["track_id"]: t for t in state["tracks"]}
    selected = [t["track_id"] for t in state["tracks"] if t["selected"]]
    # REAPER allows multiple ordinary markers to share a displayed number.
    markers = {}
    if p.mode == "markers":
        for marker in state["markers"]:
            if not marker["region"]:
                markers.setdefault(marker["marker_id"], []).append(marker["position"])
    if p.mode == "single" and len(p.items) != 1:
        raise RequestError("Single mode requires one clip.")
    if p.mode == "sequence" and p.interval_sec == 0:
        raise RequestError("Use a positive interval.")
    base = {"edit_cursor": state["cursor"], "time_selection": state["time_selection"][0]}.get(
        p.base_position, p.base_position
    )
    if p.base_position == "time_selection" and state["time_selection"][0] >= state["time_selection"][1]:
        raise RequestError("No time selection.")
    items = []
    next_start = None
    for index, spec in enumerate(p.items):
        clip = session.clips[spec.clip_id]
        asset = session.checked(clip.asset_id)
        track = spec.track_id
        if not track:
            if p.mode == "stack" and index < len(selected):
                track = selected[index]
            elif p.mode != "stack" and len(selected) == 1:
                track = selected[0]
        if track not in tracks:
            raise RequestError("Choose a target track GUID for each ambiguous placement.")
        if clip.channels > tracks[track]["channels"]:
            raise RequestError("Source exceeds target channel count. Choose a wider track.")
        speed = spec.speed if p.source_mode in ("parameters", "render") else 1.0
        reverse = bool(spec.reverse) if p.source_mode in ("parameters", "render") else False
        if clip.loop:
            if p.source_mode != "render":
                raise RequestError("Loop crossfades require rendered audio.")
            # A rendered period starts after the overlap. Match export_take's rounding, including speed.
            first = clip.start_frame + clip.loop["fade"]
            frames = round((clip.end_frame - first) * clip.sample_rate / (speed * clip.sample_rate))
            length = transformed_length(frames, clip.sample_rate)
            offset = max(0, clip.anchor_frame - first)
            if reverse:
                offset = clip.end_frame - first - 1 - offset
            snap = min(frames - 1, round(offset / speed)) / clip.sample_rate
        else:
            snap = ((clip.end_frame - 1 - clip.anchor_frame) if reverse else (clip.anchor_frame - clip.start_frame))
            snap = snap / (clip.sample_rate * speed)
            length = transformed_length(clip.end_frame - clip.start_frame, clip.sample_rate, speed)
        target = base
        if p.mode == "markers":
            if spec.marker_id not in markers:
                raise RequestError("Choose an existing non-region marker.")
            positions = markers[spec.marker_id]
            if len(positions) != 1:
                raise RequestError("Marker number is ambiguous. Choose a unique marker or use a custom position.")
            target = positions[0]
        elif p.mode == "sequence" and index:
            target = base + index * p.interval_sec if p.interval_sec else next_start + snap
        start = target + spec.offset_ms / 1000 - snap
        if not math.isfinite(start) or start < 0:
            raise RequestError("Placement starts before project zero. Move the target or trim pre-roll.")
        if (
            index
            and p.mode == "takes"
            and (track, start, length, snap)
            != tuple(items[0][k] for k in ("track_id", "position", "length", "snap_offset"))
        ):
            raise RequestError("Takes require one track, equal positions, lengths and snap offsets.")
        if p.mode == "sequence" and index and track != items[0]["track_id"]:
            raise RequestError("Sequence requires a single track.")
        if p.mode == "stack" and any(i["track_id"] == track for i in items):
            raise RequestError("Stack requires distinct tracks.")
        next_start = start + length
        items.append(
            dict(
                clip_id=clip.clip_id,
                revision=clip.revision,
                name=clip.label if clip.loop and clip.label else os.path.basename(asset.path),
                track_id=track,
                track_name=tracks[track]["name"],
                position=start,
                length=length,
                snap_offset=snap,
                source_offset=clip.start_frame / clip.sample_rate if p.source_mode in ("reference", "parameters") else 0,
                source_length=length if clip.loop else (clip.end_frame - clip.start_frame) / clip.sample_rate,
                speed=speed,
                gain_db=spec.gain_db if p.source_mode in ("parameters", "render") else 0,
                reverse=reverse,
                pan=spec.pan if p.source_mode in ("parameters", "render") else 0,
                eq=spec.eq,
            )
        )
    return dict(
        plan_id=handle("plan"),
        project_id=p.project_id,
        project_name=state["project_name"],
        version=state["version"],
        source_mode=p.source_mode,
        mode=p.mode,
        items=items,
        capabilities=transfer_capabilities(items),
        status="prepared",
    )


def prepare_replace(session, p, state):
    if p.project_id != state["project_id"]:
        raise RequestError("Active project changed.")
    selected = state.get("selected_items", [])
    if len(selected) != len(p.items):
        raise RequestError("Select the target REAPER Items and prepare again.")
    proposals = []
    for old, spec in zip(selected, p.items, strict=True):
        if old["item_id"] != spec.item_id or (spec.take_id and old.get("take_id") != spec.take_id):
            raise RequestError("A selected Item or Take changed. Read REAPER again.")
        clip = session.clips[spec.clip_id]
        asset = session.checked(clip.asset_id)
        speed = spec.speed if p.source_mode in ("parameters", "render") else 1.0
        raw_source_length = (clip.end_frame - clip.start_frame) / clip.sample_rate
        source_length = (
            transformed_length(clip.end_frame - clip.start_frame, clip.sample_rate, speed)
            if p.source_mode in ("render", "parameters")
            else raw_source_length
        )
        proposals.append(
            dict(
                item_id=old["item_id"], take_id=old.get("take_id", ""), clip_id=clip.clip_id,
                revision=clip.revision, name=os.path.basename(asset.path), path=asset.path,
                start_frame=clip.start_frame, end_frame=clip.end_frame, anchor_frame=clip.anchor_frame,
                 rate=clip.sample_rate, channels=clip.channels, length=source_length,
                 source_length=source_length, source_file_length=raw_source_length,
                 source_offset=clip.start_frame / clip.sample_rate if p.source_mode in ("reference", "parameters") else 0,
                boundary=spec.boundary,
                speed=speed,
                gain_db=spec.gain_db if p.source_mode in ("parameters", "render") else 0,
                reverse=bool(spec.reverse) if p.source_mode in ("parameters", "render") else False,
                eq=spec.eq if p.source_mode in ("parameters", "render") else None,
            )
        )
    try:
        planned = replace_preflight(selected, proposals)
    except ValueError as exc:
        raise RequestError(str(exc)) from exc
    return dict(
        plan_id=handle("plan"), project_id=p.project_id, project_name=state["project_name"], version=state["version"],
        source_mode=p.source_mode, operation="replace", mode="replace", items=planned,
        capabilities=transfer_capabilities(planned), status="prepared",
    )


def prepare_layers(session, p, state):
    if p.project_id != state["project_id"]:
        raise RequestError("Active project changed.")
    tracks = {t["track_id"]: t for t in state["tracks"]}
    selected = [t["track_id"] for t in state["tracks"] if t["selected"]]
    if not selected:
        raise RequestError("Select target tracks or provide track GUIDs.")
    grouped = {}
    for index, spec in enumerate(p.items):
        clip = session.clips[spec.clip_id]
        asset = session.checked(clip.asset_id)
        track = spec.track_id or selected[index % len(selected)]
        if track not in tracks:
            raise RequestError("Choose an existing target track GUID.")
        if clip.channels > tracks[track]["channels"]:
            raise RequestError("Source exceeds target channel count. Choose a wider track.")
        speed = spec.speed if p.source_mode in ("parameters", "render") else 1.0
        reverse = bool(spec.reverse) if p.source_mode in ("parameters", "render") else False
        snap = ((clip.end_frame - 1 - clip.anchor_frame) if reverse else (clip.anchor_frame - clip.start_frame))
        snap /= clip.sample_rate * speed
        length = transformed_length(clip.end_frame - clip.start_frame, clip.sample_rate, speed)
        pan = float(spec.pan)
        if abs(pan) > 1:
            pan /= 100
        grouped.setdefault(spec.column, []).append(
            dict(
                clip_id=clip.clip_id, revision=clip.revision, name=os.path.basename(asset.path), path=asset.path,
                start_frame=clip.start_frame, end_frame=clip.end_frame, anchor_frame=clip.anchor_frame,
                rate=clip.sample_rate, channels=clip.channels,
                track_id=track, track_name=tracks[track]["name"], position=spec.offset_ms / 1000 - snap,
                 length=length, snap_offset=snap, source_length=(clip.end_frame - clip.start_frame) / clip.sample_rate,
                 source_file_length=(clip.end_frame - clip.start_frame) / clip.sample_rate,
                 source_offset=clip.start_frame / clip.sample_rate if p.source_mode in ("reference", "parameters") else 0, speed=speed,
                gain_db=spec.gain_db if p.source_mode in ("parameters", "render") else 0,
                reverse=reverse, pan=pan,
                processing=clip.processing if p.source_mode in ("parameters", "render") else None,
                loop=clip.loop if p.source_mode in ("parameters", "render") else None,
            )
        )
    base = state["cursor"]
    columns = []
    flat = []
    cursor = base
    for column_index in sorted(grouped):
        preview = preview_boundaries((dict(items=grouped[column_index]),), policy=p.boundary)
        local_start = preview["start"]
        column_items = []
        for item in preview["columns"][0]["items"]:
            item = dict(item)
            original = next(source for source in grouped[column_index] if source["clip_id"] == item["clip_id"])
            trim_head = float(item.get("trim_head", 0))
            trim_tail = float(item.get("trim_tail", 0))
            if trim_head or trim_tail:
                rate = original["rate"]
                speed = original.get("speed", 1)
                reverse = bool(original.get("reverse", False))
                source_head = trim_tail if reverse else trim_head
                source_tail = trim_head if reverse else trim_tail
                start_frame = original["start_frame"] + round(source_head * rate * speed)
                end_frame = original["end_frame"] - round(source_tail * rate * speed)
                if not start_frame < end_frame:
                    raise RequestError("A layer becomes empty after the common trim.")
                if p.source_mode in ("reference", "parameters"):
                    item["source_offset"] = start_frame / rate
                else:
                    item["render_start_frame"] = start_frame
                    item["render_end_frame"] = end_frame
                    item["source_offset"] = 0
                item["source_length"] = (end_frame - start_frame) / rate
            if item.get("action") == "pad":
                # Padding before a source cannot be represented by a positive
                # REAPER start offset. Render the common boundary explicitly.
                item["render_required"] = True
            item = dict(item, column=column_index, position=cursor + item["position"] - local_start)
            column_items.append(item)
            flat.append(item)
        column = dict(preview["columns"][0], column=column_index)
        column["start"] = cursor
        column["end"] = cursor + preview["length"]
        column["requires_confirmation"] = preview["requires_confirmation"]
        column["items"] = column_items
        columns.append(column)
        cursor += preview["length"]
    return dict(
        plan_id=handle("plan"), project_id=p.project_id, project_name=state["project_name"], version=state["version"],
        source_mode=p.source_mode, operation="layers", mode="columns", boundary=p.boundary, columns=columns,
        items=flat, capabilities=transfer_capabilities(flat),
        requires_confirmation=any(column.get("requires_confirmation") for column in columns), status="prepared",
    )


def prepare_loop(session, p, state):
    from soundexplorer_mcp.schema import Prepare

    mode = "single" if len(p.items) == 1 else "sequence"
    spec = Prepare(
        project_id=p.project_id, mode=mode, source_mode=p.source_mode, base_position=p.base_position,
        items=p.items,
    )
    plan = prepare(session, spec, state)
    return dict(plan, operation="loop", mode="loop")


def check_receipt(plan, result):
    actual = result["items"]
    expected = plan["items"]
    if plan.get("mode") == "stems" and result["status"] == "success":
        created = result.get("created", {})
        required = {f"new:{i + 1}" for i in range(plan["new_tracks"])}
        assigned = {created.get(item["track_id"], item["track_id"]) for item in expected}
        if set(created) != required or len(assigned) != plan["track_count"] or not all(assigned):
            result.update(status="partial", message="Track creation mismatch. Inspect REAPER before continuing.")
        else:
            expected = [dict(item, track_id=created.get(item["track_id"], item["track_id"])) for item in expected]
    if plan.get("operation") == "replace":
        if result["status"] == "success" and (
            len(actual) != len(expected)
            or any(
                not row.get("source_verified")
                or row.get("item_id") != item["item_id"]
                or row.get("take_id") != item.get("take_id")
                or row.get("clip_id") != item["clip_id"]
                or not math.isclose(
                    row.get("length", 0), item.get("item_length", item.get("target_length", item["length"])),
                    abs_tol=1e-7, rel_tol=0,
                )
                for row, item in zip(actual, expected)
            )
        ):
            result.update(status="partial", message="Replacement readback mismatch. Inspect REAPER before continuing.")
        return dict(result, plan_id=plan["plan_id"], expected_count=len(expected))
    if result["status"] == "success" and (
        len(actual) != len(expected)
        or any(
            not row["source_verified"]
            or not row["item_id"]
            or not row["take_id"]
            or row["track_id"] != item["track_id"]
            or row["clip_id"] != item["clip_id"]
            or any(
                not math.isclose(row[k], item[k], abs_tol=1e-7, rel_tol=0)
                for k in ("position", "length", "source_offset", "snap_offset")
            )
            for row, item in zip(actual, expected)
        )
    ):
        result.update(status="partial", message="Readback mismatch. Inspect REAPER before continuing.")
    if result["status"] == "success" and plan.get("mode") == "stems":
        plan["items"] = expected
    return dict(result, plan_id=plan["plan_id"], expected_count=len(expected))


def commit(session, entry, root, folder):
    plan = entry["plan"]
    key = plan["plan_id"]
    current = context(session, root)
    if any(current[k] != plan[k] for k in ("project_id", "version")):
        raise RequestError("Project changed. Prepare again.")
    if plan.get("operation") == "replace":
        selected = current.get("selected_items", [])
        if len(selected) != len(plan["items"]) or any(
            old.get("item_id") != item["item_id"] or old.get("take_id", "") != item.get("take_id", "")
            for old, item in zip(selected, plan["items"], strict=True)
        ):
            raise RequestError("Selected Item or Take changed. Prepare again.")
        rows = []
        sources = []
        for index, item in enumerate(plan["items"], 1):
            clip = session.clips[item["clip_id"]]
            if clip.revision != item["revision"]:
                raise RequestError("Clip edited. Prepare again.")
            asset = session.checked(clip.asset_id)
            path = item["path"]
            rendered = plan["source_mode"] == "render"
            if rendered:
                path = _render_transfer_source(session, asset, clip, item, plan, folder, index)
                info = sf.info(path)
                file_source_length = info.frames / info.samplerate
            else:
                file_source_length = item.get("source_file_length", item.get("source_length", item["length"]))
            sources.append((asset, clip))
            rows.append(
                [
                    "replace_item", clip.clip_id, item["item_id"], item.get("take_id", ""), path,
                    item["source_offset"], file_source_length,
                    item.get("item_length", item["length"]), item["rate"], item["channels"],
                    1 if rendered else item.get("speed", 1), 0 if rendered else item.get("gain_db", 0),
                    0 if rendered else int(bool(item.get("reverse", False))),
                    item.get("boundary", "preserve"),
                ]
            )
        for asset, _ in sources:
            asset.check()
        rows.insert(0, ["commit", int(time.time()) + 5, plan["project_id"], plan["version"], "replace"])
        entry["result"] = dict(plan_id=key, status="unknown", message="Check status and the target project. Do not resubmit.")
        result = request(session, root, key, rows)
        if result is not None:
            entry["result"] = check_receipt(plan, result)
        return entry["result"]
    sources = []
    for item in plan["items"]:
        clip = session.clips[item["clip_id"]]
        if clip.revision != item["revision"]:
            raise RequestError("Clip edited. Prepare again.")
        asset = session.checked(clip.asset_id)
        sources.append((asset, clip))
    rows = []
    for index, ((asset, clip), item) in enumerate(zip(sources, plan["items"], strict=True), 1):
        path = asset.path
        rendered = plan["source_mode"] == "render"
        if rendered:
            path = _render_transfer_source(session, asset, clip, item, plan, folder, index)
        # Rendered files already include speed, reverse and gain.
        rows.append(
            [
                "clip",
                clip.clip_id,
                item["track_id"],
                path,
                item["position"],
                item["length"],
                item["source_offset"],
                item["snap_offset"],
                clip.sample_rate,
                sf.info(path).channels if rendered else clip.channels,
                1 if rendered else item.get("speed", 1),
                0 if rendered else item.get("gain_db", 0),
                0 if rendered else int(bool(item.get("reverse", False))),
                item.get("pan", 0),
            ]
        )
    for asset, _ in sources:
        asset.check()
    rows.insert(0, ["commit", int(time.time()) + 5, plan["project_id"], plan["version"], plan["mode"]])
    entry["result"] = dict(
        plan_id=key, status="unknown", message="Check status and the target project. Do not resubmit."
    )
    result = request(session, root, key, rows)
    if result is not None:
        entry["result"] = check_receipt(plan, result)
    return entry["result"]


def _render_transfer_source(session, asset, clip, item, plan, folder, index):
    """Render the exact Clip parameters used by Layer/Clip audition."""

    from soundexplorer_core.studio import processing

    from .delivery import ExportOptions, export_take

    session.check()
    path = Path(asset.path)
    info = sf.info(path)
    speed = item.get("speed", 1) if plan["source_mode"] in ("parameters", "render") else getattr(clip, "speed", 1)
    reverse = bool(item.get("reverse", False)) if plan["source_mode"] in ("parameters", "render") else bool(getattr(clip, "reverse", False))
    gain = item.get("gain_db", 0) if plan["source_mode"] in ("parameters", "render") else getattr(clip, "gain", 0)
    start_frame = int(item.get("render_start_frame", clip.start_frame))
    end_frame = int(item.get("render_end_frame", clip.end_frame))
    anchor_frame = min(max(clip.anchor_frame, start_frame), end_frame - 1)
    take = dict(
        path=str(path), start=start_frame, end=end_frame, anchor=anchor_frame,
        rate=clip.sample_rate, frames=info.frames,
        channels=clip.channels, speed=speed, reverse=reverse, gain=gain,
        processing=(item.get("processing") or getattr(clip, "processing", None) or dict(bands=[], channel=0)),
        loop=None if item.get("render_required") else item.get("loop") or (
            getattr(clip, "loop", None) if not item.get("render_start_frame") else None
        ),
        label=item.get("name") or path.stem,
    )
    # Preserve exact source samples, channel mask and BWF metadata on a plain WAV cut.
    # publish_new adds a numeric suffix only when that region already exists.
    if (info.format in {"WAV", "WAVEX", "RF64"} and not take["loop"] and not item.get("render_required")
            and speed == 1 and not reverse and not gain and not processing(take).active(info.channels)):
        return export_take(take, Path(folder), index, ExportOptions(template="{source}_{start}-{end}"),
                           session.cancel.is_set)
    dest = Path(folder) / f"{path.stem}_{start_frame}-{end_frame}_{index:03d}.wav"
    options = ExportOptions(
        rate=clip.sample_rate, subtype="FLOAT", speed=bool(speed != 1),
        reverse=reverse, eq=True,
    )
    if take["loop"] and "operation" not in plan:
        return export_take(take, Path(folder), index, ExportOptions(template="{label}", subtype="FLOAT"),
                           session.cancel.is_set)
    if item.get("render_required"):
        head = max(0, round(float(item.get("head_pad", 0)) * clip.sample_rate))
        tail = max(0, round(float(item.get("tail_pad", 0)) * clip.sample_rate))
        with tempfile.TemporaryDirectory(dir=Path(folder)) as work:
            raw = Path(work) / "source.wav"
            export_take(
                take,
                Path(work),
                index,
                options,
                session.cancel.is_set,
                publish=lambda tmp, _want: (os.replace(tmp, raw) or raw),
            )
            with sf.SoundFile(raw) as reader:
                data = reader.read(reader.frames, dtype="float32", always_2d=True)
                rate = reader.samplerate
                channels = reader.channels
            expected = max(1, round(float(item["length"]) * rate))
            if head + len(data) > expected:
                raise RequestError("Rendered boundary is shorter than the requested padding.")
            tail = max(tail, expected - head - len(data))
            tail = min(tail, expected - head - len(data))
            padded = np.zeros((expected, channels), dtype=np.float32)
            padded[head : head + len(data)] = data
            padded_path = Path(work) / "padded.wav"
            sf.write(padded_path, padded, rate, format="WAV", subtype="FLOAT")
            return publish_new(padded_path, dest, session.cancel.is_set)[0]
    return export_take(
        take,
        Path(folder),
        index,
        options,
        session.cancel.is_set,
        publish=lambda tmp, want: publish_new(tmp, dest, session.cancel.is_set)[0],
    )


def transfer(session, name, p, ctx):
    root = ctx["bridge"]
    if name == "get_reaper_context":
        return context(session, root)
    if name in ("prepare_reaper_transfer", "prepare_reaper_replace", "prepare_reaper_layers", "prepare_reaper_loop"):
        if len(session.plans) >= 128:
            raise RequestError("Session plan limit reached.")
        state = context(session, root)
        operation = {
            "prepare_reaper_transfer": prepare,
            "prepare_reaper_replace": prepare_replace,
            "prepare_reaper_layers": prepare_layers,
            "prepare_reaper_loop": prepare_loop,
        }[name]
        plan = operation(session, p, state)
        session.plans[plan["plan_id"]] = dict(plan=plan, result=plan, created=time.monotonic())
        return plan
    entry = session.plans[p.plan_id]
    if entry["result"]["status"] == "unknown":
        result = receipt(root, p.plan_id)
        if result is not None:
            entry["result"] = check_receipt(entry["plan"], result)
    if name == "get_transfer_status" or entry["result"]["status"] != "prepared":
        return entry["result"]
    if not ctx.get("confirmed"):
        raise RequestError("Approval required.")
    plan = entry["plan"]
    if plan.get("operation") == "layers" and plan.get("requires_confirmation") and plan.get("boundary") == "preview":
        raise RequestError("Choose Trim or Pad and prepare the boundary again before writing.")
    if plan.get("operation") == "replace" and any(item.get("requires_confirmation") for item in plan.get("items", ())):
        if not ctx.get("confirmed"):
            raise RequestError("Approve the replacement boundary changes before writing.")
    if plan.get("source_mode") == "parameters" and plan.get("capabilities", {}).get("render_required"):
        raise RequestError("Some parameters are render-only. Choose Rendered WAV and prepare again.")
    if plan.get("source_mode") == "reference" and any(
        item.get("render_required") for item in plan.get("items", ())
    ):
        raise RequestError("This boundary needs a rendered WAV. Choose Rendered WAV and prepare again.")
    if time.monotonic() - entry["created"] > 300:
        raise RequestError("Plan expired. Prepare again.")
    if not _writes.acquire(False):
        raise RequestError("Another transfer is active.")
    try:
        return commit(session, entry, root, ctx["folder"])
    finally:
        _writes.release()
