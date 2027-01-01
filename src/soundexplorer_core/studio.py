"""Personal data stored beside collections. Coordinates are half-open source frames."""
import json
import sqlite3
import struct
from dataclasses import asdict
from pathlib import Path

import soundfile as sf  # type: ignore[import-untyped]

from .loops import Loop, clip_duration
from .metadata import _riff_chunks
from .processing import Band, Processing
from .storage import normalize_path


def recording(path, database=None):
    info = sf.info(path)
    return dict(path=str(path), start=0, end=info.frames, anchor=0, rate=info.samplerate,
                frames=info.frames, channels=info.channels, speed=1.0, reverse=False,
                processing=asdict(Processing()), gain=0, database=database, label=Path(path).stem)


def processing(take):
    data = take["processing"]
    return Processing(tuple(Band(**band) for band in data["bands"]), data["channel"])


def _clip_data(take):
    return {key: value for key, value in take.items() if key not in ("id", "bin", "path", "position")}


def validate_take(take, info=None):
    if not 0 <= take["start"] <= take["anchor"] < take["end"] <= take["frames"]:
        raise ValueError("The sync point must be inside the clip.")
    if not 0.01 <= take["speed"] <= 4 or not -120 <= take["gain"] <= 48:
        raise ValueError("Invalid speed or gain.")
    if take.get("loop"):
        Loop.from_clip(take)
    if info and (info.samplerate, info.frames, info.channels) != (take["rate"], take["frames"], take["channels"]):
        raise ValueError("Recording changed. Review clip boundaries.")


def cue_regions(take):
    """Read RIFF cue points, adtl labels and optional ltxt region lengths."""
    points: list[tuple[int, int]] = []
    labels: dict[int, str] = {}
    sizes: dict[int, int] = {}
    with Path(take["path"]).open("rb") as stream:
        for chunk in _riff_chunks(stream):
            if chunk.chunk_id not in (b"cue ", b"LIST") or chunk.effective_size > 16 * 1024 * 1024:
                continue
            body = stream.read(chunk.effective_size)
            if chunk.chunk_id == b"cue " and len(body) >= 4:
                count = min(struct.unpack_from("<I", body)[0], (len(body) - 4) // 24)
                points.extend(struct.unpack_from("<I16xI", body, 4 + i * 24) for i in range(count))
            elif body[:4] == b"adtl":
                offset = 4
                while offset + 8 <= len(body):
                    tag, size = struct.unpack_from("<4sI", body, offset)
                    payload = body[offset + 8:offset + 8 + size]
                    offset += 8 + size + (size % 2)
                    if len(payload) < 4:
                        continue
                    key = struct.unpack_from("<I", payload)[0]
                    if tag == b"labl":
                        labels[key] = payload[4:].rstrip(b"\x00").decode("utf-8", "replace")
                    if tag == b"ltxt" and len(payload) >= 8:
                        sizes[key] = struct.unpack_from("<I", payload, 4)[0]
    points.sort(key=lambda p: p[1])
    for i, (key, start) in enumerate(points):
        end = points[i + 1][1] if i + 1 < len(points) else take["frames"]
        if sizes.get(key):
            end = min(take["frames"], start + sizes[key])
        if 0 <= start < end <= take["frames"]:
            yield dict(take, start=start, end=end, anchor=start, label=labels.get(key) or f"Cue {key}")


class Studio:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS bins (
                name TEXT PRIMARY KEY, permanent INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO bins(name) VALUES('Spotting Bin');
            CREATE TABLE IF NOT EXISTS picks (
                id INTEGER PRIMARY KEY, bin TEXT NOT NULL, position INTEGER NOT NULL,
                path TEXT NOT NULL, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_bin_position ON picks(bin,position);
            CREATE TABLE IF NOT EXISTS notes (
                path TEXT PRIMARY KEY, rating INTEGER, color TEXT, tags TEXT, hidden INTEGER
            );
            CREATE TABLE IF NOT EXISTS usage_log (
                id INTEGER PRIMARY KEY, path TEXT NOT NULL, action TEXT NOT NULL,
                project TEXT, detail TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE INDEX IF NOT EXISTS idx_usage_path ON usage_log(path, action);
            CREATE TABLE IF NOT EXISTS smart_queries (name TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS layer_sets (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL, data TEXT NOT NULL,
                created TEXT DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS create_recipes (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, data TEXT NOT NULL,
                created TEXT DEFAULT CURRENT_TIMESTAMP
            );
        """)

    def save_layers(self, name, preset, results=None):
        """Append snapshots. Collecting a batch never overwrites its source preset."""
        if not name.strip() or results == []:
            raise ValueError("Enter a name and keep at least one result.")
        data = json.dumps(dict(preset=preset, results=results), ensure_ascii=False, allow_nan=False)
        with self.conn:
            return self.conn.execute("INSERT INTO layer_sets(kind,name,data) VALUES(?,?,?)",
                                     ("Preset" if results is None else "Results", name.strip(), data)).lastrowid

    def layer_sets(self):
        return self.conn.execute("SELECT id,kind,name,created FROM layer_sets ORDER BY id DESC").fetchall()

    def load_layers(self, key):
        row = self.conn.execute("SELECT data FROM layer_sets WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("Saved layers no longer available.")
        return json.loads(row[0])

    def save_create_recipe(self, name, data):
        if not str(name).strip():
            raise ValueError("Enter a name.")
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
        with self.conn:
            self.conn.execute(
                "INSERT INTO create_recipes(name,data) VALUES(?,?) "
                "ON CONFLICT(name) DO UPDATE SET data=excluded.data, created=CURRENT_TIMESTAMP",
                (str(name).strip(), encoded),
            )
        return self.conn.execute("SELECT id FROM create_recipes WHERE name=?", (str(name).strip(),)).fetchone()[0]

    def create_recipes(self):
        return self.conn.execute(
            "SELECT id,name,created FROM create_recipes ORDER BY name COLLATE NOCASE, id"
        ).fetchall()

    def load_create_recipe(self, key):
        row = self.conn.execute("SELECT data FROM create_recipes WHERE id=?", (key,)).fetchone()
        if not row:
            raise ValueError("Saved Create recipe no longer available.")
        return json.loads(row[0])

    def bins(self):
        return self.conn.execute("SELECT name, permanent FROM bins ORDER BY permanent,name COLLATE NOCASE").fetchall()

    def create(self, name, permanent=False):
        name = name.strip()
        if not name:
            raise ValueError("Enter a name.")
        with self.conn:
            self.conn.execute("INSERT INTO bins(name,permanent) VALUES(?,?)", (name, permanent))
        return name

    def save(self, batch, group="", *, replace_ids=()):
        items = []
        for take in batch:
            validate_take(take)
            data = _clip_data(take)
            data.setdefault("label", Path(take["path"]).stem)
            items.append((take["path"], json.dumps(data, ensure_ascii=False)))
        with self.conn:
            if group and not self.conn.execute("SELECT 1 FROM bins WHERE name=?", (group,)).fetchone():
                raise ValueError("Unknown bin.")
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            pos = self.conn.execute("SELECT COALESCE(MAX(position),0) FROM picks WHERE bin=?", (group,)).fetchone()[0]
            if replace_ids:
                original = self.conn.execute("SELECT position FROM picks WHERE id=? AND bin=?",
                                             (replace_ids[0], group)).fetchone()
                if not original:
                    raise ValueError("This clip has changed. Refresh the list.")
                if len(items) == len(replace_ids) == 1:
                    self.conn.execute("UPDATE picks SET path=?,data=? WHERE id=? AND bin=?",
                                      (*items[0], replace_ids[0], group))
                    return
                pos = original[0] - 1
                removed = self.conn.executemany("DELETE FROM picks WHERE id=? AND bin=?", ((i, group) for i in replace_ids))
                if removed.rowcount != len(replace_ids):
                    raise ValueError("This selection has changed. Refresh the list.")
                self.conn.execute("UPDATE picks SET position=position+? WHERE bin=? AND position>?", (len(items), group, pos))
            inserted = []
            for i, (path, encoded) in enumerate(items, 1):
                cursor = self.conn.execute("INSERT INTO picks(bin,position,path,data) VALUES(?,?,?,?)",
                                           (group, pos + i, path, encoded))
                inserted.append((cursor.lastrowid, group, path, encoded))
            return inserted

    def update_clip(self, original, **changes):
        """Merge only edited fields, preserving independent changes such as tags or bin moves."""
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute(
                "SELECT bin,position,data FROM picks WHERE id=? AND path=?", (original["id"], original["path"])
            ).fetchone()
            if row is None:
                raise ValueError("Clip no longer available. Reopen it from Clips.")
            data = json.loads(row[2])
            if any(data.get(key) != original.get(key) for key in changes):
                raise ValueError("Clip changed. Reopen it before updating.")
            data.update(changes)
            validate_take(data)
            encoded = json.dumps(data, ensure_ascii=False)
            self.conn.execute("UPDATE picks SET data=? WHERE id=?", (encoded, original["id"]))
        return dict(json.loads(encoded), id=original["id"], path=original["path"], bin=row[0], position=row[1])

    def undo_add(self, inserted):
        with self.conn:
            result = self.conn.executemany("DELETE FROM picks WHERE id=? AND bin=? AND path=? AND data=?", inserted)
            if result.rowcount != len(inserted):
                raise ValueError("These clips have changed. Review them in Clips.")

    def delete_clips(self, items):
        # All Clips and Favorites can span bins. Roll back the entire selection if any record changed.
        with self.conn:
            for item in items:
                removed = self.conn.execute(
                    "DELETE FROM picks WHERE id=? AND bin=? AND path=? RETURNING data",
                    (item["id"], item["bin"], item["path"]),
                ).fetchone()
                if removed is None or json.loads(removed[0]) != _clip_data(item):
                    raise ValueError("Clips changed. Review the selection and try again.")

    def move_clips(self, items, group, *, create=False):
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            if create:
                if not group or group in dict(self.bins()):
                    raise ValueError("Choose a different bin name.")
                self.conn.execute("INSERT INTO bins(name) VALUES(?)", (group,))
            elif group and group not in dict(self.bins()):
                raise ValueError("Unknown bin.")
            pos = self.conn.execute("SELECT coalesce(max(position),0) FROM picks WHERE bin=?", (group,)).fetchone()[0]
            for item in items:
                if item["bin"] == group:
                    continue
                pos += 1
                changed = self.conn.execute(
                    "UPDATE picks SET bin=?,position=? WHERE id=? AND bin=? AND path=?",
                    (group, pos, item["id"], item["bin"], item["path"]),
                )
                if not changed.rowcount:
                    raise ValueError("Clips changed. Refresh the list.")

    def reorder(self, group, ids):
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            existing = {row[0] for row in self.conn.execute("SELECT id FROM picks WHERE bin=?", (group,))}
            if len(ids) != len(existing) or set(ids) != existing:
                raise ValueError("Clips changed. Refresh the list.")
            self.conn.executemany("UPDATE picks SET position=? WHERE id=? AND bin=?",
                                  ((index, key, group) for index, key in enumerate(ids, 1)))

    def picks(self, group="", query="", low=0, high=0, starred=False):
        sql = "SELECT id,bin,position,path,data FROM picks"
        args: tuple[str, ...] = ()
        if group is not None:
            sql += " WHERE bin=?"
            args = (group,)
        words = query.casefold().split()
        for key, name, pos, path, data in self.conn.execute(sql + " ORDER BY bin,position,id", args):
            row = dict(json.loads(data), id=key, bin=name, position=pos, path=path)
            length = clip_duration(row)
            if length < low or (high and length > high) or (starred and not row.get("favorite")):
                continue
            if words:
                text = " ".join(str(row.get(k, "")) for k in ("label", "tags", "path", "group", "note", "bin")).casefold()
                if not all(word in text for word in words):
                    continue
            yield row

    def move(self, key, direction):
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            group, pos = self.conn.execute("SELECT bin,position FROM picks WHERE id=?", (key,)).fetchone()
            order = "position<? ORDER BY position DESC" if direction < 0 else "position>? ORDER BY position"
            other = self.conn.execute(f"SELECT id,position FROM picks WHERE bin=? AND {order} LIMIT 1", (group, pos)).fetchone()
            if other:
                self.conn.executemany("UPDATE picks SET position=? WHERE id=?", ((pos, other[0]), (other[1], key)))

    def record(self, action, path, project="", detail=None):
        with self.conn:
            self.conn.execute("INSERT INTO usage_log(path,action,project,detail) VALUES(?,?,?,?)",
                              (normalize_path(path), action, project, json.dumps(detail or {}, ensure_ascii=False)))

    def record_placement(self, plan, batch):
        with self.conn:
            self.conn.executemany("INSERT INTO usage_log(path,action,project,detail) VALUES(?,'REAPER',?,?)", (
                (normalize_path(take["path"]), plan["project_name"],
                 json.dumps(dict(take=take, placement=item, plan=plan["plan_id"]), ensure_ascii=False))
                for item, take in zip(plan["items"], batch, strict=True)
            ))

    def annotate(self, paths, rating=None, color=None, tags=None, hidden=None):
        if rating is not None and not 0 <= rating <= 5:
            raise ValueError("Rating must be between 0 and 5.")
        with self.conn:
            self.conn.executemany("""
                INSERT INTO notes VALUES(?1,coalesce(?2,0),coalesce(?3,''),coalesce(?4,''),coalesce(?5,0))
                ON CONFLICT(path) DO UPDATE SET rating=coalesce(?2,rating),color=coalesce(?3,color),
                    tags=coalesce(?4,tags),hidden=coalesce(?5,hidden)
            """, ((normalize_path(p), rating, color, tags, hidden) for p in paths))

    def save_query(self, name, data):
        if not name.strip():
            raise ValueError("Enter a collection name.")
        with self.conn:
            self.conn.execute("INSERT INTO smart_queries VALUES(?,?) ON CONFLICT(name) DO UPDATE SET data=excluded.data",
                              (name.strip(), json.dumps(data, ensure_ascii=False)))

    def queries(self):
        return {name: json.loads(data) for name, data in self.conn.execute(
            "SELECT name,data FROM smart_queries ORDER BY name COLLATE NOCASE"
        )}
