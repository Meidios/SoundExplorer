"""Index snapshots shared by the query worker and the result and folder views."""
import os
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Mapping, MutableSequence
from dataclasses import dataclass, field
from itertools import chain

from soundexplorer_core.storage import RESULT_FIELDS
from soundexplorer_core.take_query import TakeFilter

PAGE_SIZE = 500
RELEASE_BATCH_SIZE = 5000
_STRIDE = len(RESULT_FIELDS)


def folder_key(path):
    return os.path.normcase(os.path.normpath(path)).rstrip(os.sep) or os.sep


@dataclass
class FolderIndex:
    """Accumulate direct file counts from leaves to roots, without probing media."""

    roots: list
    paths: dict
    children: dict
    totals: Counter
    direct: Counter
    total: int

    @classmethod
    def build(cls, counts, roots, cancel=None):
        imports = {folder_key(root): os.path.normpath(root) for root in roots}
        paths = {}
        parents = {}
        children = defaultdict(list)
        direct = Counter()
        loose = []
        outside = set()
        # Keep confirmed scan roots visible even if the scan found no audio.
        for directory, count in ({path: 0 for path in imports.values()} | dict(counts)).items():
            if cancel is not None and cancel.is_set():
                return None
            directory = os.path.normpath(directory)
            key = folder_key(directory)
            direct[key] += count
            if key in parents:
                continue
            chain = []
            current = directory
            ancestor = key
            while ancestor not in parents and ancestor not in outside:
                chain.append((ancestor, current))
                parent = os.path.dirname(current) or os.curdir
                if parent == current:
                    break
                current, ancestor = parent, folder_key(parent)
            attached = ancestor if ancestor in parents else None
            for node, path in reversed(chain):
                if attached is None and node not in imports:
                    outside.add(node)
                    continue
                if attached is not None:
                    children[attached].append(node)
                paths[node] = imports.get(node, path)
                parents[node] = attached
                attached = node
            if attached is None and key not in paths:
                paths[key] = directory
                loose.append((key, False))
        totals = direct.copy()
        for node in reversed(parents):
            parent = parents[node]
            if parent is not None:
                totals[parent] += totals[node]
        for siblings in children.values():
            siblings.sort()
        top = [(root, True) for root in imports if root in totals] + loose
        return cls(top, paths, dict(children), totals, direct, sum(counts.values()))


class _PagedRecords:
    """An editable order over immutable pages of SQLite scalars.

    The first page and later edits are mappings. Other slots reuse the integer
    already in the path index. Only unpack a tuple when a reader needs a row.
    """

    def __init__(self, order, first, pages):
        self._set_order(order)
        self.first = first
        self.pages = pages

    def _set_order(self, slots):
        # Prepare the units of retirement in the search worker. On reset the
        # model only has to retain the batches, not copy every slot again.
        self.count = len(slots)
        self.order = [slots[i : i + RELEASE_BATCH_SIZE] for i in range(0, self.count, RELEASE_BATCH_SIZE)]

    def _record(self, slot):
        if type(slot) is not int:
            return slot
        page, offset = divmod(slot - self.first, PAGE_SIZE)
        start = offset * _STRIDE
        return self.pages[page][start : start + _STRIDE]

    def __len__(self):
        return self.count

    def __iter__(self):
        return map(self._record, chain.from_iterable(self.order))

    def _location(self, index):
        if index < 0:
            index += self.count
            if index < 0:
                raise IndexError(index)
        return divmod(index, RELEASE_BATCH_SIZE)

    def _slot(self, index):
        batch, offset = self._location(index)
        return self.order[batch][offset]

    def __getitem__(self, index):
        if isinstance(index, slice):
            slots = [self._slot(i) for i in range(*index.indices(self.count))]
            return _PagedRecords(slots, self.first, self.pages)
        return self._record(self._slot(index))

    def __setitem__(self, index, value):
        if isinstance(index, slice):
            slots = list(chain.from_iterable(self.order))
            slots[index] = value
            self._set_order(slots)
        else:
            batch, offset = self._location(index)
            self.order[batch][offset] = value

    def __delitem__(self, index):
        slots = list(chain.from_iterable(self.order))
        del slots[index]
        self._set_order(slots)

    def insert(self, index, value):
        if index >= self.count:
            if self.count % RELEASE_BATCH_SIZE == 0:
                self.order.append([])
            self.order[-1].append(value)
            self.count += 1
        else:
            slots = list(chain.from_iterable(self.order))
            slots.insert(index, value)
            self._set_order(slots)

    def sort(self, *, key, reverse):
        slots = sorted(chain.from_iterable(self.order), key=lambda slot: key(self._record(slot)), reverse=reverse)
        self._set_order(slots)


class CompactRows(MutableSequence):
    """Virtualize row dictionaries over a snapshot. Edits replace entire rows."""

    def __init__(self, records):
        self._records = records
        self._expanded = OrderedDict()

    def __len__(self):
        return len(self._records)

    def paths(self):
        return [record[0] if type(record) is tuple else record["path"] for record in self._records]

    @staticmethod
    def _mapping(record):
        return dict(zip(RESULT_FIELDS, record, strict=True)) if type(record) is tuple else record

    def __iter__(self):
        # Streaming exports and index rebuilds must not evict the visible rows.
        return map(self._mapping, self._records)

    def __getitem__(self, index):
        if isinstance(index, slice):
            return CompactRows(self._records[index])
        if index < 0:
            index += len(self._records)
            if index < 0:
                raise IndexError(index)
        cached = self._expanded.get(index)
        if cached is not None:
            self._expanded.move_to_end(index)
            return cached
        record = self._records[index]
        if type(record) is not tuple:
            return record
        row = self._mapping(record)
        self._expanded[index] = row
        if len(self._expanded) > 2 * PAGE_SIZE:
            self._expanded.popitem(last=False)
        return row

    def release_batches(self, size):
        # Normal slices share all page data. Retire the actual storage in
        # bounded chunks, even after local sorting or editing the order.
        records = self._records
        batches = records.order if isinstance(records, _PagedRecords) else (records,)
        for batch in batches:
            if len(batch) <= size:
                yield batch
            else:
                for i in range(0, len(batch), size):
                    yield batch[i : i + size]
        if isinstance(records, _PagedRecords):
            count = max(1, size // PAGE_SIZE)
            for i in range(0, len(records.pages), count):
                yield records.pages[i : i + count]

    def subset(self, indices):
        records = self._records
        if isinstance(records, _PagedRecords):
            slots = [records._slot(i) for i in indices]
            return CompactRows(_PagedRecords(slots, records.first, records.pages))
        return CompactRows([records[i] for i in indices])

    def __setitem__(self, index, value):
        self._records[index] = value
        if isinstance(index, slice):
            self._expanded.clear()
        else:
            self._expanded.pop(index if index >= 0 else len(self._records) + index, None)

    def __delitem__(self, index):
        del self._records[index]
        self._expanded.clear()

    def insert(self, index, value):
        if index < len(self._records):
            self._expanded.clear()
        self._records.insert(index, value)

    def __eq__(self, other):
        if not isinstance(other, (list, CompactRows)):
            return NotImplemented
        return len(self) == len(other) and all(left == right for left, right in zip(self, other))

    def sort(self, *, key, reverse=False):
        # Local sorts are rare. Interactive search ordering stays in SQLite.
        self._expanded.clear()
        self._records.sort(key=lambda record: key(self._mapping(record)), reverse=reverse)


class SingleLibrarySources(Mapping[str, str]):
    """Share the result index instead of storing one database path per hit."""

    def __init__(self, positions, library):
        self.positions = positions
        self.library = library

    def __getitem__(self, key):
        if key not in self.positions:
            raise KeyError(key)
        return self.library

    def __len__(self):
        return len(self.positions)

    def __iter__(self):
        return iter(self.positions)


@dataclass
class SearchResult:
    rows: list | CompactRows
    positions: dict[str, int]
    sources: Mapping[str, str]
    unavailable: tuple[str, ...] = ()
    notes: dict = field(default_factory=dict)
    take_filter: TakeFilter | None = None
    skipped_takes: int = 0
