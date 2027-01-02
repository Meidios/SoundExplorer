"""Per-connection sample exchange. Only desktop code can approve and publish an export."""

import base64
import hashlib
import io
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

from soundexplorer_core.analysis import FEATURE_WEIGHTS, compute_features
from soundexplorer_core.clips import RequestError, handle
from soundexplorer_core.source_identity import same_file_version
from soundexplorer_mcp import MAX_WAV

_DTYPES = {
    "PCM_U8": "int32",
    "PCM_16": "int32",
    "PCM_24": "int32",
    "PCM_32": "int32",
    "FLOAT": "float32",
    "DOUBLE": "float64",
}


def _source_info(reader):
    return dict(sample_rate=reader.samplerate, channels=reader.channels, total_frames=reader.frames)


def _revision(ctx):
    return tuple(ctx["selected"]), ctx.get("wave_range"), ctx["folder"]


@dataclass
class StagedAudio:
    temporary: tempfile.TemporaryDirectory
    receipt: dict
    deadline: float

    def publish(self):
        if time.monotonic() >= self.deadline:
            raise RequestError("Transfer expired. Select again.")
        source = Path(self.temporary.name)
        target = source.with_name(self.receipt["directory"])
        if target.exists():
            raise RequestError("Transfer already exists.")
        source.rename(target)
        self.temporary.cleanup()
        return self.receipt


def _copy_verified(session, item, target):
    """Copy the decoded sample words without normalization or a floating-point round trip."""
    asset = session.checked(item["asset_id"])
    dtype = _DTYPES[item["subtype"]]
    count = item["end_frame"] - item["start_frame"]
    expected = hashlib.sha256()
    with open(asset.path, "rb") as src, sf.SoundFile(src) as reader:
        if not same_file_version(asset.version, os.fstat(src.fileno())) or reader.subtype != item["subtype"]:
            raise RequestError("Source changed. Select again.")
        if any(item[k] != v for k, v in _source_info(reader).items()):
            raise RequestError("Source format changed. Select again.")
        reader.seek(item["start_frame"])
        with sf.SoundFile(target, "x", reader.samplerate, reader.channels, reader.subtype, format="WAV") as writer:
            remaining = count
            while remaining:
                session.check()
                block = reader.read(min(remaining, 32768), dtype=dtype, always_2d=True)
                if not len(block) or not np.isfinite(block).all():
                    raise RequestError("Invalid or truncated source audio.")
                expected.update(block.tobytes())
                writer.write(block)
                remaining -= len(block)
    asset.check()
    actual = hashlib.sha256()
    with sf.SoundFile(target) as check:
        if (check.frames, check.samplerate, check.channels, check.subtype) != (
            count,
            item["sample_rate"],
            item["channels"],
            item["subtype"],
        ):
            raise RequestError("WAV metadata verification failed.")
        for block in check.blocks(32768, dtype=dtype, always_2d=True):
            session.check()
            actual.update(block.tobytes())
    if expected.digest() != actual.digest():
        raise RequestError("WAV sample verification failed.")
    with target.open("rb") as stream:
        return dict(item, frames=count, file_name=target.name, sha256=hashlib.file_digest(stream, "sha256").hexdigest())


class SampleExchange:
    def __init__(self):
        self.references = {}
        self.selection = None
        self.plan = None

    def reference(self, session, p, ctx):
        if hasattr(p, "wav_base64"):
            try:
                data = base64.b64decode(p.wav_base64, validate=True)
                if len(data) > MAX_WAV or data[:4] not in (b"RIFF", b"RF64") or data[8:12] != b"WAVE":
                    raise ValueError
                stream = sf.SoundFile(io.BytesIO(data))
            except (ValueError, RuntimeError, OSError, sf.SoundFileError) as exc:
                raise RequestError("Supply valid WAV bytes up to 8 MiB.") from exc
        else:
            stream = sf.SoundFile(ctx["chosen_wav"])
        with stream as reader:
            start = p.start_frame
            end = reader.frames if p.end_frame is None else p.end_frame
            count = end - start
            if reader.format not in ("WAV", "WAVEX", "RF64") or not 0 <= start < end <= reader.frames:
                raise RequestError("Choose a WAV and valid source frame boundaries.")
            if count > 30 * reader.samplerate or count * reader.channels > 8_000_000:
                raise RequestError("Choose a reference up to 30 seconds and 8 million samples.")
            reader.seek(start)
            data = reader.read(count, dtype="float32", always_2d=True)
            if len(data) != count or not np.isfinite(data).all():
                raise RequestError("Invalid reference audio.")
            vector = compute_features(data, reader.samplerate, cancelled=session.cancel.is_set)
            if len(vector.valid_values().keys() & FEATURE_WEIGHTS.keys()) < 5:
                raise RequestError("Reference analysis is incomplete.")
            key = handle("reference")
            self.references = {key: vector}
            return dict(reference_id=key, start_frame=start, end_frame=end, **_source_info(reader))

    def snapshot(self, session, ctx):
        self.plan = self.selection = None
        if not 1 <= len(ctx["selected"]) <= 8:
            raise RequestError("Select between one and eight sources.")
        items = []
        for row in session.selected_assets(ctx["selected"]):
            asset = session.checked(row["asset_id"])
            with sf.SoundFile(asset.path) as reader:
                a, b = ctx.get("wave_range") or (0, reader.frames)
                if not 0 <= a < b <= reader.frames:
                    raise RequestError("Stale waveform selection.")
                items.append(
                    dict(
                        asset_id=asset.id,
                        name=row["name"],
                        start_frame=a,
                        end_frame=b,
                        anchor_frame=a,
                        subtype=reader.subtype,
                        **_source_info(reader),
                    )
                )
        key = handle("selection")
        self.selection = key, _revision(ctx), time.monotonic() + 120, items
        return dict(selection_id=key, items=items, order="table", expires_in_sec=120)

    def validate(self, ctx, key):
        if not self.selection or key != self.selection[0] or time.monotonic() >= self.selection[2]:
            raise RequestError("Unknown or expired selection. Select again.")
        if _revision(ctx) != self.selection[1]:
            raise RequestError("Selection or Transfer folder changed. Select again.")
        return self.selection[3]

    def prepare(self, session, p, ctx):
        self.plan = None
        sources = {i["asset_id"]: i for i in self.validate(ctx, p.selection_id)}
        clips = [session.clips[key] for key in p.clip_ids or ()]
        order = [clip.asset_id for clip in clips] or p.asset_ids or list(sources)
        if set(order) != set(sources) or (not clips and len(order) != len(sources)):
            raise RequestError("The order must cover exactly the selected sources.")
        items = []
        size = 0
        for index, key in enumerate(order):
            session.checked(key)
            item = sources[key].copy()
            if clips:
                clip = clips[index]
                if not item["start_frame"] <= clip.start_frame < clip.end_frame <= item["end_frame"]:
                    raise RequestError("Clip exceeds the selected range.")
                item.update(
                    clip_id=clip.clip_id,
                    revision=clip.revision,
                    start_frame=clip.start_frame,
                    end_frame=clip.end_frame,
                    anchor_frame=clip.anchor_frame,
                )
            count = item["end_frame"] - item["start_frame"]
            if item["subtype"] not in _DTYPES:
                raise RequestError("Select lossless PCM or floating-point audio.")
            size += count * item["channels"] * np.dtype(_DTYPES[item["subtype"]]).itemsize
            if count > 30 * item["sample_rate"] or size > 128 * 1024**2:
                raise RequestError("Limit each layer to 30 seconds and the decoded batch to 128 MiB.")
            items.append(item)
        self.plan = dict(transfer_id=handle("transfer"), selection_id=p.selection_id, items=items)
        return dict(self.plan, status="prepared")

    def pending(self, p, ctx):
        if not self.plan or p.transfer_id != self.plan["transfer_id"]:
            raise RequestError("Unknown or expired transfer.")
        self.validate(ctx, self.plan["selection_id"])
        return self.plan

    def stage(self, session, p, ctx):
        plan = self.pending(p, ctx)
        self.plan = None
        if ctx.get("confirmed") is not True:
            raise RequestError("Desktop approval required.")
        selected = self.validate(ctx, plan["selection_id"])
        if [r["asset_id"] for r in session.selected_assets(ctx["selected"])] != [r["asset_id"] for r in selected]:
            raise RequestError("Index changed. Select again.")
        folder = Path(ctx["folder"])
        folder.mkdir(parents=True, exist_ok=True)
        temp = tempfile.TemporaryDirectory(dir=folder, prefix=".pending-")
        try:
            files = []
            for index, item in enumerate(plan["items"], 1):
                if "clip_id" in item and session.clips[item["clip_id"]].revision != item["revision"]:
                    raise RequestError("Clip changed. Prepare again.")
                files.append(_copy_verified(session, item, Path(temp.name) / f"{index:02d}.wav"))
            for item in files:
                session.checked(item["asset_id"])
            receipt = dict(status="success", transfer_id=p.transfer_id, directory=p.transfer_id, files=files)
            return StagedAudio(temp, receipt, self.selection[2])
        except BaseException:
            temp.cleanup()
            raise
