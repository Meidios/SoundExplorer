"""One session per pipe. Workers never touch widgets or a GUI SQLite connection."""

import base64
import heapq
import io
import os
from contextlib import ExitStack, closing
from dataclasses import dataclass
from itertools import batched, chain, islice
from threading import Event

import numpy as np
import soundfile as sf

from soundexplorer_core.analysis import (
    FEATURE_WEIGHTS,
    feature_vector_from_mapping,
    robust_statistics,
)
from soundexplorer_core.clips import AudioClip, RequestError, handle, make_clip
from soundexplorer_core.events import DEFAULT_REGIONS, TakeSettings, analyze
from soundexplorer_core.source_identity import SourceIdentity, same_file_version
from soundexplorer_core.storage import AudioFilters, LibraryQueries, normalize_path
from soundexplorer_services import loop_index
from soundexplorer_services.sample_exchange import SampleExchange
from soundexplorer_services.search import connect, similarity_distances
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
        self._current_assets = {}
        self.last_selection = {}
        self.pages = {}
        self.clips = {}
        self.regions = {}
        self.segments = {}
        self.plans = {}
        self.approved = False
        self.exchange = SampleExchange()

    def check(self):
        if self.cancel.is_set():
            raise InterruptedError

    def register(self, database, row):
        row = dict(row)
        key = (database, row["path"])
        existing = self._current_assets.get(key)
        if existing is not None and "mtime_ns" in row and existing.row == row:
            return existing
        if len(self.assets) >= 10000:
            raise RequestError("Session asset limit reached. Reconnect.")
        asset = Asset(handle("asset"), database, row)
        self._current_assets[key] = asset
        self.assets[asset.id] = asset
        return asset

    def _remember_page(self, kind, ids):
        key = handle("search")
        self.pages[key] = (kind, ids)
        if len(self.pages) > 256:
            old_kind, old_ids = self.pages.pop(next(iter(self.pages)))
            if old_kind == "segment":
                for item in old_ids:
                    self.segments.pop(item, None)
        return key

    def _segment_clip(self, key):
        s = self.segments[key]
        return AudioClip(
            handle("clip"), s["asset_id"], s["start_frame"], s["end_frame"],
            s["anchor_frame"], s["sample_rate"], s["channels"], s["name"], 1,
        )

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
            kind, ids = self.pages[p.search_id] if p.search_id else ("asset", p.asset_ids)
            if kind == "segment":
                if hasattr(p, "collection_id"):
                    raise RequestError("Collections contain whole files. Confirm the source asset IDs instead.")
                ids = [self.segments[key]["asset_id"] for key in ids]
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

    def _matches(self, p, scope, *, full_scope=False):
        mode = p.match_mode
        if mode == "auto":
            mode = "natural" if any("\u3400" <= c <= "\u9fff" for c in p.query) else "exact"
        filters = AudioFilters(
            p.category, p.duration_min_sec, p.duration_max_sec, p.channels[0] if len(p.channels) == 1 else 0,
            natural=mode == "natural",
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
                simple = not (p.cat_id or len(p.channels) > 1 or hasattr(p, "asset_id") or hasattr(p, "reference_id"))
                cursor = LibraryQueries(conn).iter_search(
                    text,
                    compact=True,
                    features=True,
                    personal_paths=paths,
                    filters=filters,
                    sort_field=p.sort,
                    descending=p.descending,
                    limit=p.offset + p.limit + 1 if simple and not full_scope else None,
                    automation=True,
                    interactive=mode != "exact",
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

    def path_scope(self, p, context):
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
        return scope

    def search(self, p, context):
        scope = self.path_scope(p, context)
        # File sort options must never decide the statistics population or
        # break distance ties differently for consecutive pages.
        similar = hasattr(p, "asset_id") or hasattr(p, "reference_id")
        query = p.model_copy(update={"sort": "name", "descending": False}) if similar else p
        with closing(self._matches(query, scope)) as rows:
            if similar:
                if hasattr(p, "reference_id"):
                    reference = None
                    vector = self.exchange.references[p.reference_id]
                else:
                    ref = self.asset(p.asset_id)
                    reference = normalize_path(ref.path)
                    vector = feature_vector_from_mapping(ref.row)
                    if ref.row["analysis_state"] != "ready":
                        raise RequestError("Reference analysis is incomplete.")
                if len(vector.valid_values().keys() & FEATURE_WEIGHTS.keys()) < 5:
                    raise RequestError("Reference analysis is incomplete.")
                ready = ((db, row) for db, row in rows if row["analysis_state"] == "ready")
                sample = list(islice(ready, 2048))
                stats = robust_statistics([vector] + [feature_vector_from_mapping(r) for _, r in sample])
                columns = tuple(FEATURE_WEIGHTS)
                target = np.asarray([getattr(vector, name) for name in columns], dtype=float)

                def ranked():
                    index = 0
                    for batch in batched(chain(sample, ready), 2048):
                        self.check()
                        matrix = np.empty((len(batch), len(columns)))
                        for i, (_, row) in enumerate(batch):
                            candidate = feature_vector_from_mapping(row)
                            matrix[i] = [getattr(candidate, name) for name in columns]
                        distances = similarity_distances(matrix, target, None, stats, self.cancel,
                                                         supplied=hasattr(p, "reference_id"))
                        if distances is None:
                            raise InterruptedError
                        for i in np.flatnonzero(np.isfinite(distances)):
                            db, row = batch[i]
                            if normalize_path(row["path"]) != reference:
                                yield float(distances[i]), index + int(i), db, row
                        index += len(batch)

                hits = heapq.nsmallest(p.offset + p.limit + 1, ranked())[p.offset :]
            else:
                hits = [(None, 0, db, r) for db, r in islice(rows, p.offset, p.offset + p.limit + 1)]
        results = []
        for distance, _, database, row in hits[: p.limit]:
            result = self.register(database, row).public()
            if distance is not None:
                result["distance"] = distance
            results.append(result)
        key = self._remember_page("asset", [r["asset_id"] for r in results])
        return dict(search_id=key, results=results, has_more=len(hits) > p.limit, offset=p.offset)

    def loop_slices(self, p, ctx):
        databases = list(dict.fromkeys(self.libraries[name] for name in (p.libraries or self.libraries)))
        target = self.exchange.references[p.reference_id] if p.reference_id else None
        hits = loop_index.search(databases, ctx["settings"], p.query, self.cancel,
                                 target=target, limit=p.offset + p.limit + 1)
        page = hits[p.offset:p.offset + p.limit]
        sources = [(r["database"], r["path"]) for r in page]
        rows = self.indexed_rows(sources)
        results = []
        for source, item in zip(sources, page):
            asset = self.register(source[0], rows[source])
            asset.check()
            if not (0 <= item["start"] < item["end"] <= item["frames"] and item["rate"] > 0):
                raise RequestError("Invalid slice. Analyze the source again.")
            key = handle("segment")
            segment = dict(segment_id=key, asset_id=asset.id, name=os.path.basename(asset.path),
                           start_frame=item["start"], end_frame=item["end"], anchor_frame=item["anchor"],
                           sample_rate=item["rate"], channels=item["channels"], total_frames=item["frames"],
                           duration_sec=(item["end"]-item["start"]) / item["rate"], tags=item["tags"].split(),
                           distance=item.get("distance"))
            self.segments[key] = segment
            results.append(segment)
        key = self._remember_page("segment", [r["segment_id"] for r in results])
        return dict(search_id=key, results=results, has_more=len(hits) > p.offset+p.limit, offset=p.offset,
                    coverage="completed_loop_analysis_only")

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
        for key in ("match_mode", "category", "duration_min_sec", "duration_max_sec", "channels", "exclude", "query", "libraries", "sort", "descending", "offset", "cat_id"):
            setattr(query, key, getattr(p, key))
        # Segment ranking needs the full authorized file scope before it can
        # expand files into detected Takes.  The segment result itself is
        # paged after feature ranking.
        query.offset = 0
        query.limit = 100_000_000
        rows = [dict(row, database=database, source_index=index)
                for index, (database, row) in enumerate(self._matches(query, scope))]
        if not rows:
            return dict(search_id=self._remember_page("segment", []), results=[], has_more=False, offset=p.offset)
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
        # The ranker replaces name and duration with the Take's values. The
        # asset must always represent its original, unmodified source row.
        for row in candidates[p.offset : p.offset + p.limit]:
            self.check()
            original = rows[row["source_index"]]
            candidate = self.register(original["database"], {
                k: v for k, v in original.items() if k not in ("database", "source_index")
            })
            candidate.check()
            key = handle("segment")
            segment = dict(
                segment_id=key,
                asset_id=candidate.id,
                name=row.get("name") or os.path.basename(row["path"]),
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
        search_id = self._remember_page("segment", [row["segment_id"] for row in results])
        return dict(search_id=search_id, results=results, has_more=len(candidates) > p.offset + p.limit, offset=p.offset)

    def view(self, p):
        ids = []
        clips = []
        if hasattr(p, "search_id"):
            if sum(map(bool, (p.search_id, p.asset_ids, p.clip_ids))) != 1:
                raise RequestError("Provide one candidate list or search ID.")
            kind, ids = self.pages[p.search_id] if p.search_id else ("asset", p.asset_ids)
            if kind == "segment":
                clips = [self._segment_clip(key) for key in ids]
            else:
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
        matching = ctx.get("settings", {}).get("mcp_matching", True) is True
        if name == "get_library_permissions":
            return dict(ctx["public"], offline_matching=matching)
        if name in ("register_reference_wav", "search_loop_slices", "find_similar_reference",
                    "find_similar", "find_similar_segments", "register_reference_audio"):
            if not matching:
                raise RequestError("Offline matching disabled. Check Settings > Integrations.")
            if not self.libraries:
                raise RequestError("No authorized library.")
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
        if name == "search_loop_slices":
            return self.loop_slices(p, ctx)
        if name in ("register_reference_audio", "register_reference_wav"):
            return self.exchange.reference(self, p, ctx)
        if name == "get_candidate_selection":
            return self.exchange.snapshot(self, ctx)
        if name in ("prepare_audio_transfer", "commit_audio_transfer"):
            if not ctx["public"]["permissions"]["handoff"]:
                raise RequestError("Source WAV export disabled.")
            if name == "prepare_audio_transfer":
                return self.exchange.prepare(self, p, ctx)
            return self.exchange.stage(self, p, ctx)
        if name in ("search_sounds", "find_similar", "find_similar_reference"):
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
            clip = self._segment_clip(p.segment_id)
            asset = self.checked(clip.asset_id)
            if len(self.clips) >= 5000:
                raise RequestError("Clip limit reached. Reconnect.")
            self.clips[clip.clip_id] = clip
            return [asset], [clip]
        if name in ("select_clip", "show_results", "audition"):
            if name == "audition":
                if p.action == "stop":
                    return [], []
                if bool(p.asset_id) == bool(p.clip_id):
                    raise RequestError("Choose one clip or asset.")
            return self.view(p)
        from .reaper_bridge import transfer

        return transfer(self, name, p, ctx)
