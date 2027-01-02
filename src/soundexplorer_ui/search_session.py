"""Own the current query, selection restoration and result delivery on the GUI thread."""

import os
from dataclasses import asdict, replace

from PySide6.QtCore import QObject, QSize, Qt, QTimer
from PySide6.QtWidgets import QListWidgetItem

from soundexplorer_core.events import RegionSettings
from soundexplorer_core.storage import AudioFilters, normalize_path
from soundexplorer_services.search import SearchController, SearchRequest
from soundexplorer_ui.discovery import scope_text
from soundexplorer_ui.icons import icon
from soundexplorer_ui.results import SORT_FIELDS, TableSelection
from soundexplorer_ui.search_controls import describe_filters

from . import motion
from .i18n import tr


class SearchSession(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.controller = SearchController(self)
        self._first_page_generation = None
        self._keep_thumbnails = False
        self.awaiting_results = False
        self._scope = None
        self.pending_selection = None
        self.reference = None
        self._history_request = None
        self.debounce = QTimer(self, singleShot=True, interval=38)
        self.debounce.timeout.connect(self.refresh)
        self.ucs_wait = QTimer(self, singleShot=True, interval=160)
        self.ucs_wait.timeout.connect(lambda: window.cnt.setText(tr("Searching…")))
        window.inp.textChanged.connect(self.text_changed)
        window.inp.requestSuggestions.connect(self._suggest)
        self.controller.suggestions.connect(window.inp.show_matches)
        self.controller.ucsCounts.connect(window.ucsBrowser.counts_ready)
        self.controller.folders.connect(window._folders_ready)
        self.controller.firstPage.connect(self.first_page)
        self.controller.takeProgress.connect(self.take_progress)
        self.controller.ready.connect(self.ready)
        self.controller.clipResults.connect(self.show_clips)
        self.controller.changed.connect(self.merge_changes)
        self.controller.failed.connect(self.failed)
        window.tbl.model().thumbnailRequested.connect(self.controller.request_thumbnails)
        window.tbl.model().selectAllDeferred.connect(self._defer_select_all)
        self.controller.thumbnails.connect(self.thumbnails_ready)

    def _defer_select_all(self):
        self.pending_selection = None
        self.parent().statusBar().showMessage(tr("Selecting all when search finishes…"), 3000)

    def _suggest(self, prefix, token):
        window = self.parent()
        collection = window._collection_filter
        if prefix.startswith(("#", "@")):
            window.personalFilters.suggest(prefix, token)
            return
        paths = window.coldb.get_collection_paths(collection) if collection is not None else None
        if window._show_marked_only:
            paths = list(window._marked_paths) if paths is None else [p for p in paths if normalize_path(p) in window._marked_paths]
        filters = window._filters
        if filters.match == "exact":
            filters = replace(filters, match="prefix")
        head = window.inp._head.removesuffix("-")
        self.controller.suggest(window._databases(), prefix, token, text=head + prefix,
                                folder=window._folder_filter if collection is None else "", paths=paths, filters=filters)

    def close(self, shutdown):
        self.debounce.stop()
        self.ucs_wait.stop()
        self.parent().tbl.model().cancel_thumbnails()
        self.controller.close(shutdown)

    def _current(self, generation):
        return not self.controller.closed and generation == self.controller.generation

    def take_progress(self, generation, done, total):
        if self._current(generation):
            self.parent().cnt.setText(tr("Takes {0:,}/{1:,}", done, total))

    def text_changed(self):
        if self.controller.closed:
            return
        self.ucs_wait.stop()
        self.parent()._update_tab_label()
        self.parent().tbl.model().cancel_thumbnails()
        self.controller.invalidate()
        self._history_request = None
        query = self.parent().inp.text().lower()
        # Avoid opening media for every intermediate digit as a range is typed.
        self.debounce.start(320 if "take:" in query or "takes:" in query else 38)

    def _similarity_status(self, state):
        window = self.parent()
        segment = bool(window._active_tab and window._active_tab.segment_search)
        window.similarity.display(
            state + "  ·  " + os.path.basename(self.reference),
            tr("Exit segment similarity") if segment else tr("Exit similarity"),
            window._exit_similarity,
        )
        window.similarity.label.setToolTip(self.reference)

    def _show_scope(self):
        window = self.parent()
        window.ucsBrowser.sync_selection(window._filters)
        window.personalFilters.refresh()
        filters = describe_filters(window._filters, window._show_marked_only)
        library_scope = scope_text(window._active_tab)
        window.bScope.setToolTip((library_scope or window._lib_name) + tr(" · Search scope and similarity"))
        scope = window._folder_filter or library_scope
        if window._collection_filter is not None:
            scope = tr("Collection: ") + next(
                (r[1] for r in window.coldb.list_collections() if r[0] == window._collection_filter), tr("Unavailable")
            )
        summary = "  ·  ".join(filter(None, (scope, filters)))
        window.bClearFilters.setToolTip(tr("Clear filters") + "\n" + summary)
        if not summary and window.bClearFilters.isVisible():
            motion.depart(window.bClearFilters)
        window.bClearFilters.setVisible(bool(summary))
        if summary and summary != getattr(self, "_last_summary", ""):
            motion.clear_departure(window.bClearFilters)
            motion.emphasize(window.bClearFilters, motion.MENU_MS)
        self._last_summary = summary
        window.tbl.horizontalHeader().setSortIndicatorShown(not (self.reference or (window._filters.relevance and window.inp.text())))
        window.tbl.sync_frozen()
        if self.reference:
            self._similarity_status(tr("Sorting by segment similarity") if window._active_tab.segment_search else tr("Sorting by similarity"))
        else:
            window.similarity.hide()

    def clear_scope(self):
        window = self.parent()
        window._active_tab.library_scope = None
        window._clear_filters()

    def show_count(self):
        window = self.parent()
        count = len(window.tbl.model().rows)
        segment = bool(window._active_tab and window._active_tab.segment_search)
        if segment:
            text = tr("1 segment") if count == 1 else tr("{0:,} segments", count)
        else:
            text = tr("1 file") if count == 1 else tr("{0:,} files", count)
        window.cnt.setText(text)
        clips = window.clipMatches.count()
        if clips:
            label = tr("1 clip") if clips == 1 else tr("{0:,} clips", clips)
            window.cnt.setText(label + (" · " + window.cnt.text() if count else ""))
        if count or clips:
            window.searchNotice.hide()
        elif window.inp.text().strip() or not window.bClearFilters.isHidden():
            window.searchNotice.display(
                tr("No matching segments") if segment else tr("No matching files"),
                tr("Clear search"),
                lambda: window._clear_filters(True),
            )
        else:
            window.searchNotice.display(tr("This library is empty"), tr("Add folder"), window._quick_add_folder)

    def show_clips(self, cancel, matches, error):
        if cancel.is_set() or self.controller.closed:
            return
        window = self.parent()
        view = window.clipMatches
        view.clear()
        height = window.tbl.verticalHeader().defaultSectionSize()
        for take in matches:
            duration = (take["end"] - take["start"]) / take["rate"]
            label = tr("Clip  ·  {0}  ·  {1}  ·  {2:.3f} s", take['label'], take['bin'] or tr('Unsorted'), duration)
            item = QListWidgetItem(icon("play"), label, view)
            item.setData(Qt.UserRole, take)
            item.setToolTip(label + "\n" + take["path"])
            item.setSizeHint(QSize(0, height))
        view.setFixedHeight(min(3, len(matches)) * height + 2 * view.frameWidth())
        view.setVisible(bool(matches))
        self.show_count()
        if error:
            window.statusBar().showMessage(tr("Clip search failed · ") + error, 5000)

    def refresh(self, _=None, selection=None, *, reference=None, commit=False, ucs=False):
        window = self.parent()
        if window._closing:
            return
        self.debounce.stop()
        self.ucs_wait.stop()
        window.clipMatches.clear()
        window.clipMatches.hide()
        header = window.tbl.horizontalHeader()
        if header.sortIndicatorSection() in SORT_FIELDS:
            window._sort_order = (header.sortIndicatorSection(), header.sortIndicatorOrder())
        collection = window._collection_filter
        text = window.inp.text().strip()
        window.tbl.set_highlight(text, window._filters)
        tab = window._active_tab
        if tab and tab.candidates is not None:
            if (
                text
                or collection is not None
                or window._folder_filter
                or window._show_marked_only
                or window._filters != AudioFilters()
                or reference
                or tab.lib_name != window._lib_name
            ):
                tab.candidates = None
                window._update_tab_label()
            else:
                self.awaiting_results = False
                self.controller.display_snapshot()
                window.takes.set_filter(None)
                self._scope = self.reference = self._history_request = self.pending_selection = None
                self._first_page_generation = None
                window.similarity.hide()
                self._show_scope()
                rows, sources, _ = tab.candidates
                window.tbl.set_rows(rows, selection, sources=sources)
                self.show_count()
                count = window.tbl.selection_count()
                if count == 1:
                    window._request_preview(False, 0)
                else:
                    window._reset_details(count)
                return
        databases = window._databases()
        segment_search = bool(tab and tab.segment_search)
        scope = (
            databases,
            collection,
            window._folder_filter,
            text,
            window._show_marked_only,
            window._filters,
            segment_search,
            tab.reference_bounds if segment_search and tab else None,
        )
        if selection is None and self._scope == scope and not reference:
            reference = self.reference
        if self._scope and self._scope[:3] != scope[:3]:
            window.inp.dismiss()
        # Swap same-library UCS results in one model reset. Clearing first makes both
        # scrollbars and the waveform pane resize while the search is in flight.
        same_source = selection is None and self._scope is not None and self._scope[:3] == scope[:3]
        self._keep_thumbnails = same_source and (
            ucs or (self._scope[4:] == scope[4:] and self._scope[3] != text))
        if self._keep_thumbnails:
            self._history_request = None
        elif selection is not None or self._scope != scope:
            if not same_source and selection is None and window.tbl.selection_count() == len(window.tbl.model().rows) > 1:
                selection = TableSelection()
            self.pending_selection = selection or self.pending_selection or window.tbl.snapshot()
            window.tbl.set_rows([], TableSelection())
            same_file = self.pending_selection.paths == (window._loaded_fp,) and window.player.ok
            window._audition.reset(preserve=same_file)
            self._history_request = None
        if commit:
            self._history_request = (text, window._lib_name, window._folder_filter, collection)
        self._scope = scope
        self.reference = reference
        if tab:
            tab.reference = reference
            if not reference:
                tab.external_reference = False
                tab.reference_bounds = None
        self._show_scope()
        window.searchNotice.hide()
        if ucs and same_source and window.tbl.model().rows:
            self.ucs_wait.start()
        else:
            window.cnt.setText(tr("Searching…"))
        request = SearchRequest(
            databases=databases,
            filters=window._filters,
            text=text,
            folder=window._folder_filter if collection is None else "",
            collection=tuple(window.coldb.get_collection_paths(collection)) if collection is not None else None,
            favorites=frozenset(window._marked_paths) if window._show_marked_only else None,
            sort_field=SORT_FIELDS.get(header.sortIndicatorSection(), "name"),
            descending=header.sortIndicatorOrder() == Qt.DescendingOrder,
            reference=reference,
            reference_bounds=tab.reference_bounds if tab else None,
            external_reference=bool(tab and tab.external_reference),
            weights=window._settings.get("similarity_weights"),
            workspace=window.coldb.path,
            region_settings=RegionSettings.from_config(window._settings),
            take_cache=window._wave_store.take_cache,
            loop_index_dir=window._settings.get("loop_index_dir"),
            segment=segment_search,
            segment_cache=window._wave_store.take_cache,
            segment_deduplicate=window._settings.get("segment_deduplicate", True) is not False,
        )
        window.tbl.model().cancel_thumbnails()
        self.awaiting_results = True
        self.controller.submit(request)

    def first_page(self, generation, result):
        window = self.parent()
        if not self._current(generation):
            return
        if window.tbl.model().rows:
            if not result.take_filter:
                return
            # A cold Take search may read many recordings. Show its first matches
            # even when the preceding text query left a populated table in place.
            self.pending_selection = self.pending_selection or window.tbl.snapshot()
            if window._loaded_fp and normalize_path(window._loaded_fp) not in result.positions:
                window._audition.reset(preserve=True)
        # Keep the original selection until later pages arrive. User input takes priority.
        window.takes.set_filter(result.take_filter)
        window.tbl.model().notes = result.notes
        window.tbl.set_rows(result.rows, self.pending_selection, positions=result.positions, sources=result.sources)
        if self.pending_selection == TableSelection():
            self.pending_selection = None
        self._first_page_generation = generation
        window.tbl.model().partial = True

    def ready(self, generation, result):
        window = self.parent()
        if not self._current(generation):
            return
        self.ucs_wait.stop()
        self.awaiting_results = False
        selection = self.pending_selection
        self.pending_selection = None
        if self.reference:
            self._similarity_status(
                tr("Sorted by segment similarity") if window._active_tab.segment_search else tr("Sorted by similarity")
            )
            if window._active_tab.segment_search:
                if (selection is None or selection == TableSelection()) and result.rows:
                    first = result.rows[0]
                    key = window.tbl.model().row_key(first)
                    selection = TableSelection((first["path"],), first["path"], 0, (key,), key)
            elif not window._active_tab.external_reference:
                selection = TableSelection((self.reference,), self.reference)
        window.tbl.model().notes = result.notes
        window.personalInfo.refresh()
        window.tbl.model().source_names = dict(zip(window.dbmgr.library_paths(), window.dbmgr.list_libs())) if len(self._scope[0]) > 1 else {}

        if self._first_page_generation == generation and selection is None:
            select_all = window.tbl.model().select_all_pending
            window.tbl.model().complete_page(result)
            if select_all:
                window.tbl.selectAll()
                window.statusBar().clearMessage()
            window.space.schedule_refresh()
        else:
            window.tbl.set_rows(
                result.rows, selection, positions=result.positions, sources=result.sources,
                keep_thumbnails=self._keep_thumbnails,
            )
        self._first_page_generation = None
        window.takes.set_filter(result.take_filter)
        self.controller.refresh_clips()
        count = window.tbl.selection_count()
        if count != 1:
            window._reset_details(count)
        elif not window._preview.pending and (
            not window.wav.isEnabled() or window.infoPanel.path != os.path.normpath(window.tbl.get_selected_paths()[0])
        ):
            window._request_preview(False, 0, restoring=True)
        self.show_count()
        if selection and selection.reveal and not count:
            window.statusBar().showMessage(tr("The sound is no longer in this library."), 6000)
        if result.skipped_takes:
            window.statusBar().showMessage(tr("Take search skipped {0:,} unreadable or changed files.", result.skipped_takes), 8000)
        if result.unavailable:
            names = [window.tbl.model().source_names.get(path, os.path.basename(path)) for path in result.unavailable]
            window.statusBar().showMessage(tr("Offline libraries · ") + ", ".join(names), 12000)
        if self._history_request:
            window.search_history.add(
                *self._history_request,
                len(result.rows),
                filters={**asdict(window._filters), "marked": window._show_marked_only,
                         "library_scope": window._active_tab.library_scope,
                         "authorized_only": window._active_tab.authorized_only},
            )
            self._history_request = None
            window._update_hist_list()

    def merge_changes(self, generation, result):
        window = self.parent()
        if not self._current(generation):
            return
        if self.reference:
            return
        window.tbl.model().merge_batch(result)
        window.space.changed()
        self.show_count()

    def failed(self, generation, message):
        window = self.parent()
        if not self._current(generation):
            return
        self.ucs_wait.stop()
        self.awaiting_results = False
        window.tbl.model().select_all_pending = window.tbl.model().partial = False
        if not window.tbl.model().rows:
            window.space.clear()
        elif window.space.isVisible():
            window.space.schedule_refresh()
        if self.reference:
            self._similarity_status(tr("Similarity unavailable"))
        if not window.tbl.get_selected_paths():
            window._reset_details()
        window.cnt.setText(tr("Failed"))
        window.searchNotice.display(tr("Search failed · ") + message, tr("Retry"), self.refresh)

    def thumbnails_ready(self, generation, images):
        window = self.parent()
        if self._current(generation):
            window.tbl.model().accept_thumbnails(images)
