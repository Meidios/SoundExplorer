"""File jobs never own widgets. Native drag starts on the GUI thread after verification."""

import json
import os
import sqlite3
import tempfile
from contextlib import ExitStack, closing
from pathlib import Path
from threading import Event

import soundfile as sf
from PySide6.QtCore import QThread, Signal

from soundexplorer_core.metadata import MetadataPatch, read_audio_metadata, write_metadata
from soundexplorer_core.processing import Processing, Processor
from soundexplorer_core.regions import export_audio_region
from soundexplorer_core.safety import recovery_advice
from soundexplorer_core.source_identity import SourceIdentity
from soundexplorer_core.storage import LibraryQueries

from .transfer_files import TransferChangedError, discard_transfer, publish_new


def indexed_field(row, key):
    if key != "keywords":
        return row[key] or ""
    try:
        raw = json.loads(row["metadata_json"] or "{}")
    except (TypeError, ValueError):
        return ""
    if isinstance(raw, dict):
        return str(next((raw[k] for k in ("Keywords", "keywords", "KEYWORDS", "TXXX:Keywords") if k in raw), ""))
    return ""


def metadata_row(database, path, sources):
    db_path = sources.get(path)
    if not db_path or db_path == database.path:
        return database.get_by_path(path)
    with closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        return LibraryQueries(conn).get_by_path(path)


class MetadataTask(QThread):
    progressed = Signal(int)

    def __init__(self, targets, fields, *, fill=(), changes=None):
        super().__init__()
        self.targets = tuple(targets)
        self.fields = dict(fields)
        self.changes = changes
        self.fill = frozenset(fill)
        self.processed = 0
        self.skipped = 0
        self.written = 0
        self.failures = []
        self.warnings = []

    def run(self):
        with ExitStack() as stack:
            databases = {}
            for index, (path, db_path) in enumerate(self.targets, 1):
                if self.isInterruptionRequested():
                    break
                try:
                    if db_path not in databases:
                        conn = stack.enter_context(
                            closing(sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=rw", uri=True))
                        )
                        conn.row_factory = sqlite3.Row
                        databases[db_path] = LibraryQueries(conn)
                    db = databases[db_path]
                    row = db.get_by_path(path)
                    if not row:
                        raise ValueError("Missing library record")
                    fields = self.fields.copy()
                    expected = SourceIdentity.from_row(row)
                    stat = os.stat(path)
                    current = SourceIdentity.from_stat(stat)
                    if self.changes is not None:
                        stamp, patch = self.changes[path]
                        if stamp != current:
                            raise ValueError("File changed after preview. Preview again.")
                        fields = patch.copy()
                    if self.fill:
                        disk = read_audio_metadata(path)
                        for key in self.fill:
                            attr = MetadataPatch.field_name(key)
                            if indexed_field(row, key).strip() or getattr(disk, attr).strip():
                                fields.pop(key)
                    if not fields:
                        self.skipped += 1
                        continue
                    if current.stale_index(expected):
                        raise ValueError("Source changed since indexing. Rescan before writing metadata.")
                    result = write_metadata(path, MetadataPatch.from_mapping(fields), expected_stat=stat)
                    if not result.success:
                        raise ValueError(result.error_message)
                    self.written += 1
                    if result.warning:
                        self.warnings.append(f"{path}  ·  {result.warning}")
                    try:
                        raw = result.metadata.raw
                        fields["metadata_json"] = json.dumps(raw, ensure_ascii=False) if raw else ""
                        with db.conn:
                            db.update_metadata(path, fields, source_stat=result.source_stat, expected=expected)
                    except Exception as exc:
                        raise ValueError("File written, index update failed. Rescan this file.") from exc
                except Exception as error:
                    detail = (
                        recovery_advice(error)
                        if isinstance(error, (OSError, sqlite3.Error, sf.SoundFileError))
                        else str(error)
                    )
                    self.failures.append(f"{path}  ·  {detail}")
                finally:
                    self.processed = index
                    self.progressed.emit(index)


class MediaShutdown(QThread):
    """Join only file workers here. Cancellation, timers and audio streams stay on the GUI thread."""

    def __init__(self):
        super().__init__()
        self._joins = []

    def stop_pool(self, pool, *, cancel_futures=True):
        pool.shutdown(wait=False, cancel_futures=cancel_futures)
        self._joins.append(pool.shutdown)

    def stop_feeder(self, feeder):
        self._joins.append(feeder.join)

    def run(self):
        for join in self._joins:
            join()
        self._joins.clear()


class FileDragCheck(QThread):
    """A network stat can block well past the end of a drag gesture."""

    def __init__(self, candidates, processing=None, directory=None):
        super().__init__()
        self.original_paths = []
        self.candidates = candidates
        self.processing = processing
        self.directory = directory
        self.transfers = []
        self.error = None
        self.paths = []
        self.cancelled = False

    def cancel(self):
        self.cancelled = True
        for task in self.transfers:
            task.cancelled = True

    def discard(self):
        for task in self.transfers:
            task.discard()

    def run(self):
        for path in self.candidates:
            if self.cancelled:
                break
            if not os.path.isfile(path):
                continue
            self.original_paths.append(path)
            if self.processing and self.processing.active(2):
                task = RegionTransfer(path, path, None, None, self.directory, 0, 1, processing=self.processing)
                self.transfers.append(task)
                if self.cancelled:
                    break
                task.run()
                if not task.output:
                    self.error = task.error
                    break
                path = str(task.output)
            self.paths.append(path)
        if self.cancelled or self.error:
            self.discard()
            self.paths.clear()


class RegionTransfer(QThread):
    def __init__(self, source, name, data, rate, directory, start, end, *, frames=None, processing=None, take=None):
        super().__init__()
        self.source = source
        self.name = name
        self.data = data
        self.rate = rate
        self.directory = Path(directory)
        self.frames = frames
        self.processing = processing or Processing()
        self.take = take
        self.bounds = (start, end)
        self.cancelled = False
        self.output = None
        self._output_stat = None
        self.error = None

    def cancel(self):
        self.cancelled = True
        self.requestInterruption()

    def _cancelled(self):
        return self.cancelled or self.isInterruptionRequested()

    def run(self):
        try:
            if self._cancelled():
                return
            source_stat = os.stat(self.source) if self.source else None
            info = sf.info(self.source) if self.source else None
            total = info.frames if info else len(self.data)
            if self.frames is None:
                # Keep the older ratio-based entry point for existing callers.
                start, end = (round(x * total) for x in self.bounds)
            else:
                if self.frames != total or (info and info.samplerate != self.rate):
                    raise ValueError("Source changed since preview")
                start, end = self.bounds
            if not 0 <= start < end <= total:
                raise ValueError("Invalid region")
            self.start_ratio, self.end_ratio = start / total, end / total
            self.directory.mkdir(parents=True, exist_ok=True)
            dest = self.directory / f"{Path(self.name).stem}_{start}-{end}.wav"
            if info and self.take:
                from .delivery import ExportOptions, export_take

                if self.take["path"] != self.source:
                    raise ValueError("Audition changed since preview")
                render = dict(self.take, start=start, end=end, anchor=start)
                if (start, end) != (self.take["start"], self.take["end"]):
                    # A drag outside the selection can target another detected region.
                    render.pop("loop", None)
                self.output = export_take(
                    render, self.directory, 1,
                    ExportOptions(template="{source}_{start}-{end}", speed=True, reverse=True, subtype="FLOAT"),
                    self._cancelled, publish=self._publish,
                )
            elif info:
                result = export_audio_region(
                    self.source,
                    dest,
                    start,
                    end,
                    cancelled=self._cancelled,
                    source_stat=source_stat,
                    publish=self._publish,
                    processing=self.processing,
                )
                self.output = result.path
            else:
                self.output = self._write_buffer(dest, start, end)
            if self._cancelled():
                self.discard()
        except InterruptedError:
            self.cancelled = True
        except (OSError, sf.SoundFileError) as error:
            self.error = recovery_advice(error)
        except Exception as error:
            self.error = str(error)

    def _publish(self, temporary, requested):
        path, self._output_stat = publish_new(temporary, requested, self._cancelled)
        return path

    def _write_buffer(self, dest, start, end):
        channels = 1 if self.data.ndim == 1 else self.data.shape[1]
        with tempfile.NamedTemporaryFile(dir=self.directory, suffix=".partial.wav", delete=False) as temp:
            path = Path(temp.name)
        try:
            processor = Processor(self.processing, self.rate, channels)
            data = self.data[start:end].reshape(-1, channels)
            channels = processor.channels
            sf.write(path, processor.process(data), self.rate, format="WAV", subtype="FLOAT")
            info = sf.info(path)
            if (info.frames, info.channels, info.samplerate) != (end - start, channels, self.rate):
                raise RuntimeError("Region export verification failed")
            return self._publish(path, dest)
        except Exception:
            path.unlink(missing_ok=True)
            raise

    def discard(self):
        if self.output is not None:
            try:
                discard_transfer(self.output, self._output_stat)
            except TransferChangedError as error:
                self.error = str(error)
            except OSError as error:
                self.error = recovery_advice(error)
            self.output = None
            self._output_stat = None


class RegionDrag(RegionTransfer):
    """Retain the worker until Qt reports whether the receiver accepted the WAV."""

    prepared = Signal()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._decision = Event()
        self.dragging = False
        self.accepted = False

    def cancel(self):
        # QDrag.exec runs a nested event loop. A mouse release or a close
        # during that loop must not remove a file the receiver is still opening.
        if not self.dragging:
            super().cancel()
            self._decision.set()

    def finish_drag(self, accepted):
        self.accepted = accepted
        self._decision.set()

    def run(self):
        super().run()
        if self.output is None:
            return
        self.prepared.emit()
        self._decision.wait()
        if not self.accepted:
            self.discard()
