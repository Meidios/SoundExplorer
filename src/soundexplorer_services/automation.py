"""One session per pipe. Workers never touch widgets or a GUI SQLite connection."""

import base64
import heapq
import io
import math
import os
from contextlib import ExitStack, closing
from dataclasses import dataclass
from itertools import chain, islice
from threading import Event

import soundfile as sf

from soundexplorer_core.analysis import (
    FEATURE_WEIGHTS,
    feature_vector_from_mapping,
    robust_statistics,
    similarity_distance,
)
from soundexplorer_core.clips import AudioClip, RequestError, handle, make_clip
from soundexplorer_core.events import DEFAULT_REGIONS, TakeSettings, analyze
from soundexplorer_core.source_identity import SourceIdentity, same_file_version
from soundexplorer_core.storage import AudioFilters, LibraryQueries, normalize_path
from soundexplorer_services.search import connect
from soundexplorer_services.segment_search import similar_segments

_NOCASE = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


@dataclass
class Asset:
    id: str
    database: str
    row: dict
    version: os.stat_result | None = None

    @property
    def path(self):
        return self.row["path"]

    def check(self):
        current = os.stat(self.path)
        if self.version and not same_file_version(self.version, current):
            raise RequestError("Source changed. Search and select again.")
        indexed = SourceIdentity(self.row.get("source_size"), self.row.get("mtime_ns"))
        if SourceIdentity.from_stat(current).conflicts_with(indexed):
            raise RequestError("Index is stale. Refresh the library.")
        self.version = current
        return current

    def public(self):
        r = self.row
        features = feature_vector_from_mapping(r).valid_values() if r["analysis_state"] == "ready" else {}
        return dict(
            asset_id=self.id,
            name=os.path.basename(self.path),
            description=(r["descr"] or "")[:512],
            category=r["category"],
            subcategory=r["subcategory"],
            cat_id=r["cateid"],
            library=r["library"],
            sample_rate=r["rate"],
            channels=r["channels"],
            duration_sec=r["duration"],
            format=r["fmt"],
            analysis_state=r["analysis_state"],
            features=features,
        )


class Session:
    def __init__(self):
        self.cancel = Event()
        self.assets = {}
        self.last_selection = {}
        self.pages = {}
        self.clips = {}
        self.regions = {}
        self.segments = {}
        self.plans = {}
        self.approved = False

    def check(self):
        if self.cancel.is_set():
            raise InterruptedError

    def register(self, database, row):
        if len(self.assets) >= 10000:
            raise RequestError("Session asset limit reached. Reconnect.")
        asset = Asset(handle("asset"), database, dict(row))
        self.assets[asset.id] = asset
        return asset

    def asset(self, key):
        result = self.assets[key]
        self.check()
        if result.database not in self.libraries.values():
            raise RequestError("Library unavailable.")
        return result

    def checked(self, key):
        asset = self.asset(key)
        asset.check()
        return asset

    def indexed_rows(self, sources):
        """Resolve each selected file in its original library, including after a rescan."""
        groups = {}
        for database, path in sources:
            if database not in self.libraries.values():
                raise RequestError("Library unavailable.")
            groups.setdefault(database, []).append(path)
        rows = {}
        for database, paths in groups.items():
            self.check()
            with closing(connect(database, self.cancel)) as conn:
                for row in LibraryQueries(conn).iter_search(paths=paths, compact=True, features=True, automation=True):
                    rows[database, row["path"]] = dict(row)
        if any(key not in rows for key in sources):
            raise RequestError("Asset unavailable. Search and select again.")
        return rows

    def result_assets(self, p, ctx):
        if "selected" in ctx:
            sources = ctx["selected"]
            rows = self.indexed_rows(sources)
            assets = [Asset("", db, rows[db, path]) for db, path in sources]
        else:
            ids = self.pages[p.search_id] if p.search_id else p.asset_ids
            assets = [self.asset(key) for key in dict.fromkeys(ids)]
            self.indexed_rows([(asset.database, asset.path) for asset in assets])
        if not assets:
            raise RequestError("No files selected.")
        unique = {}
        for asset in assets:
            self.check()
            asset.check()
            unique.setdefault(normalize_path(asset.path), asset)
        return list(unique.values())

    def selected_assets(self, sources):
        # Polling a 100-row selection should not consume 100 new handles on each read.
        rows = self.indexed_rows(sources)
        selection = {}
        for key in sources:
            asset = self.last_selection.get(key)
            if asset is None or asset.row != rows[key]:
                asset = self.register(key[0], rows[key])
            selection[key] = asset
        self.last_selection = selection
        return [asset.public() for asset in selection.values()]

    def _matches(self, p, scope):
        filters = AudioFilters(
            p.category, p.duration_min_sec, p.duration_max_sec, p.channels[0] if len(p.channels) == 1 else 0
        )
        if p.duration_max_sec and p.duration_min_sec > p.duration_max_sec:
            raise RequestError("Invalid duration bounds.")
        if any(any(c.isspace() or c in '"|' for c in word) for word in p.exclude):
            raise RequestError("Use individual excluded words.")
        text = " ".join([p.query, *("-" + word for word in p.exclude)])
        seen = set()
        dbs = list(dict.fromkeys(self.libraries[name] for name in (p.libraries or self.libraries)))
        paths = list(scope) if scope is not None else None

        # Merge sorted cursors instead of filling an entire page from the first library.
        def stream_for(db, cursor):
            for row in cursor:
                yield db, row

        def order(pair):
            value = pair[1][p.sort]
            if isinstance(value, str):
                # Match SQLite NOCASE (ASCII folding only).
                value = value.translate(_NOCASE)
            return value is not None, value

        with ExitStack() as readers:
            streams = []
            for db in dbs:
                self.check()
                conn = readers.enter_context(closing(connect(db, self.cancel)))
                simple = not (p.cat_id or len(p.channels) > 1 or hasattr(p, "asset_id"))
                cursor = LibraryQueries(conn).iter_search(
                    text,
                    compact=True,
                    features=True,
                    personal_paths=paths,
                    filters=filters,
                    sort_field=p.sort,
                    descending=p.descending,
                    limit=p.offset + p.limit + 1 if simple else None,
                    automation=True,
                )
                streams.append(stream_for(db, cursor))
            for db, row in heapq.merge(*streams, key=order, reverse=p.descending):
                self.check()
                if p.channels and row["channels"] not in p.channels:
                    continue
                if p.cat_id and (row["cateid"] or "").casefold() != p.cat_id.casefold():
                    continue
                if len(dbs) > 1:
                    key = normalize_path(row["path"])
                    if key in seen:
                        continue
                    seen.add(key)
                yield db, row

    def search(self, p, context):
        scope = None
        if p.collection_id is not None or p.favorites_only:
            with closing(connect(context["shared"], self.cancel)) as db:
                if p.collection_id is not None:
                    scope = {
                        normalize_path(r[0])
                        for r in db.execute(
                            "SELECT file_path FROM collection_items WHERE collection_id=?", (p.collection_id,)
                        )
                    }
                if p.favorites_only:
                    fav = {normalize_path(r[0]) for r in db.execute("SELECT path FROM favorites")}
                    scope = fav if scope is None else scope & fav
        with closing(self._matches(p, scope)) as rows:
            if hasattr(p, "asset_id"):
                ref = self.asset(p.asset_id)
                vector = feature_vector_from_mapping(ref.row)
                if (
                    ref.row["analysis_state"] != "ready"
                    or len(vector.valid_values().keys() & FEATURE_WEIGHTS.keys()) < 5
                ):
                    raise RequestError("Reference analysis is incomplete.")
                # Bound statistics memory even on a shared library with no cached statistics.
                sample = list(islice(rows, 2048))
                stats = robust_statistics(
                    [vector] + [feature_vector_from_mapping(r) for _, r in sample if r["analysis_state"] == "ready"]
                )

                def ranked():
                    for idx, (db, r) in enumerate(chain(sample, rows)):
                        if r["analysis_state"] != "ready" or normalize_path(r["path"]) == normalize_path(ref.path):
                            continue
                        score = similarity_distance(vector, feature_vector_from_mapping(r), stats)
                        if math.isfinite(score):
                            yield score, idx, db, r

                hits = heapq.nsmallest(p.offset + p.limit + 1, ranked())[p.offset :]
            else:
                hits = [(None, 0, db, r) for db, r in islice(rows, p.offset, p.offset + p.limit + 1)]
        results = []
        for distance, _, database, row in hits[: p.limit]:
            result = self.register(database, row).public()
            if distance is not None:
                result["distance"] = distance
            results.append(result)
        key = handle("search")
        self.pages[key] = [r["asset_id"] for r in results]
        if len(self.pages) > 256:
            self.pages.pop(next(iter(self.pages)))
        return dict(search_id=key, results=results, has_more=len(hits) > p.limit, offset=p.offset)

    def search_segments(self, p, context):
        scope = None
        if p.collection_id is not None or p.favorites_only:
            with closing(connect(context["shared"], self.cancel)) as db:
                if p.collection_id is not None:
                    scope = {
                        normalize_path(r[0])
                        for r in db.execute(
                            "SELECT file_path FROM collection_items WHERE collection_id=?", (p.collection_id,)
                        )
                    }
                if p.favorites_only:
                    fav = {normalize_path(r[0]) for r in db.execute("SELECT path FROM favorites")}
                    scope = fav if scope is None else scope & fav
        query = type("FileSearch", (), {})()
        for key in ("category", "duration_min_sec", "duration_max_sec", "channels", "exclude", "query", "libraries", "sort", "descending", "offset", "cat_id"):
            setattr(query, key, getattr(p, key))
        # Segment ranking needs the full authorized file scope before it can
        # expand files into detected Takes.  The segment result itself is
        # paged after feature ranking.
        query.offset = 0
        query.limit = 100_000_000
        rows = [dict(row, database=database) for database, row in self._matches(query, scope)]
        if not rows:
            return dict(search_id=handle("search"), results=[], has_more=False, offset=0)
        if p.reference_clip_id:
            clip = self.clips[p.reference_clip_id]
            asset = self.checked(clip.asset_id)
            reference = (asset.path, clip.start_frame, clip.end_frame)
        else:
            asset = self.checked(p.reference_asset_id)
            with sf.SoundFile(asset.path) as reader:
                start = 0 if p.start_frame is None else p.start_frame
                end = reader.frames if p.end_frame is None else p.end_frame
            reference = (asset.path, start, end)
        candidates = similar_segments(
            reference,
            rows,
            region_settings=DEFAULT_REGIONS,
            take_settings=TakeSettings(),
            cache=context.get("segment_cache"),
            weights=None,
            cancel=self.cancel,
            limit=p.offset + p.limit + 1,
            deduplicate=p.deduplicate,
        )
        results = []
        for row in candidates[p.offset : p.offset + p.limit]:
            database = row.get("database") or self.libraries.get(row.get("library"))
            if not database:
                continue
            candidate = self.register(database, row)
            key = handle("segment")
            segment = dict(
                segment_id=key,
                asset_id=candidate.id,
                name=row.get("name") or os.path.basename(row["path"]),
                path=row["path"],
                start_frame=row["start_frame"],
                end_frame=row["end_frame"],
                anchor_frame=row["anchor_frame"],
                sample_rate=row["rate"],
                channels=row["channels"],
                duration_sec=row["segment_duration"],
                distance=row.get("distance"),
            )
            self.segments[key] = segment
            results.append(segment)
        search_id = handle("search")
        self.pages[search_id] = [row["segment_id"] for row in results]
        return dict(search_id=search_id, results=results, has_more=len(candidates) > p.offset + p.limit, offset=p.offset)

    def view(self, p):
        ids = []
        clips = []
        if hasattr(p, "search_id"):
            if sum(map(bool, (p.search_id, p.asset_ids, p.clip_ids))) != 1:
                raise RequestError("Provide one candidate list or search ID.")
            ids = self.pages[p.search_id] if p.search_id else p.asset_ids
            clips = [self.clips[key] for key in p.clip_ids]
        elif p.clip_id:
            clips = [self.clips[p.clip_id]]
        else:
            ids = [p.asset_id]
        if clips:
            ids = [c.asset_id for c in clips]
        assets = [self.checked(key) for key in ids]
        if not assets:
            raise RequestError("No candidates to display.")
        return assets, clips

    def run(self, name, p, ctx):
        self.libraries = ctx["libraries"]
        self.check()
        if name == "get_library_permissions":
            return ctx["public"]
        if name == "get_context":
            result = dict(ctx["public"])
            selected = ctx.get("selected", [])
            if selected:
                assets = self.selected_assets(selected)
                if result["selected_count"] == 1:
                    result["asset"] = assets[0]
                else:
                    result["selected_assets"] = assets
            return result
        if name == "list_libraries":
            return dict(libraries=list(self.libraries), collections=ctx["collections"])
        if name in ("search_sounds", "find_similar"):
            return self.search(p, ctx)
        if name == "find_similar_segments":
            return self.search_segments(p, ctx)
        if name == "select_results":
            assets = self.result_assets(p, ctx)
            self.last_selection = {(asset.database, asset.path): asset for asset in assets}
            return assets
        if name == "add_to_collection":
            return self.result_assets(p, ctx)
        if name == "inspect_sounds":
            return dict(results=[self.asset(key).public() for key in p.asset_ids])
        if name == "analyze_regions":
            asset = self.checked(p.asset_id)
            try:
                result = analyze(asset.path, p, self.check)
            except ValueError as exc:
                raise RequestError("Check the analysis range or use a shorter window.") from exc
            asset.check()
            if len(self.regions) + len(result["regions"]) > 10000:
                raise RequestError("Region limit reached. Reconnect.")
            for region in result["regions"]:
                region["region_id"] = handle("region")
                self.regions[region["region_id"]] = (asset.id, region)
            return dict(result, asset_id=asset.id)
        if name == "create_clips":
            if len(self.clips) + len(p.clips) > 5000:
                raise RequestError("Clip limit reached. Reconnect.")
            created = []
            for spec in p.clips:
                asset = self.checked(spec.asset_id)
                source, region = self.regions[spec.region_id] if spec.region_id else (asset.id, None)
                if source != asset.id:
                    raise RequestError("Region belongs to another asset.")
                created.append(make_clip(spec, asset.id, sf.info(asset.path), region))
                asset.check()
            self.clips.update((clip.clip_id, clip) for clip in created)
            return dict(clips=[c.public() for c in created])
        if name == "update_clip":
            old = self.clips[p.clip_id]
            asset = self.checked(old.asset_id)
            new = make_clip(p, asset.id, sf.info(asset.path), old=old)
            asset.check()
            self.clips[p.clip_id] = new
            return new.public()
        if name == "preview_audio":
            clip = self.clips[p.clip_id]
            asset = self.checked(clip.asset_id)
            n = min(round(p.duration_sec * clip.sample_rate), clip.end_frame - clip.start_frame)
            if not 0 < n * clip.channels <= 1_400_000:
                raise RequestError("Choose a shorter preview.")
            with sf.SoundFile(asset.path) as src:
                src.seek(clip.start_frame)
                data = src.read(n, dtype="float32", always_2d=True)
            asset.check()
            out = io.BytesIO()
            sf.write(out, data, clip.sample_rate, format="WAV", subtype="PCM_16")
            return dict(audio=base64.b64encode(out.getvalue()).decode(), frames=len(data), sample_rate=clip.sample_rate)
        if name == "select_segment":
            segment = self.segments[p.segment_id]
            clip = AudioClip(
                handle("clip"), segment["asset_id"], segment["start_frame"], segment["end_frame"],
                segment["anchor_frame"], segment["sample_rate"], segment["channels"], segment["name"], 1,
            )
            return self.view(type("View", (), {"clip_id": None, "asset_id": segment["asset_id"]})())[0], [clip]
        if name in ("select_clip", "show_results", "audition"):
            if name == "audition":
                if p.action == "stop":
                    return [], []
                if bool(p.asset_id) == bool(p.clip_id):
                    raise RequestError("Choose one clip or asset.")
            return self.view(p)
        from .reaper_bridge import transfer

        return transfer(self, name, p, ctx)
