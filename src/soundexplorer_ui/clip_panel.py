"""Docked clip browser, backed by the same records as the detailed editor."""

import sqlite3
from collections import OrderedDict

from PySide6.QtCore import QEvent, QLine, QRect, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QComboBox,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_core.loops import clip_duration
from soundexplorer_core.storage import normalize_path
from soundexplorer_services.search import SearchController

from . import motion, signal_graphics, theme
from .chrome import ShortcutMenu, button, menu_section
from .delivery import export_dialog, reaper_dialog
from .i18n import tr
from .icons import icon, menu_icon
from .shortcuts import shortcut_hint
from .spotting import add_picks, current_bin, edit_take, mark_transferred, show_picks, transfer_clips
from .waveform_render import _waveform_amplitude_for_pixels, _waveform_arrays


class ClipDelegate(QStyledItemDelegate):
    def createEditor(self, parent, option, index):
        editor = QLineEdit(parent)
        editor.setObjectName("rename")
        editor.setAccessibleName(tr("Rename clip"))
        return editor

    def updateEditorGeometry(self, editor, option, index):
        editor.setGeometry(option.rect.adjusted(22, 5, -8, -30))

    def setModelData(self, editor, model, index):
        name = editor.text().strip()
        panel = self.parent().panel
        take = panel.rows[index.row()]
        if not name or name == take["label"]:
            return
        try:
            panel.rows[index.row()] = panel.w.studio.update_clip(take, label=name)
            model.setData(index, name, Qt.EditRole)
        except (ValueError, sqlite3.Error) as exc:
            panel.w.statusBar().showMessage(str(exc), 5000)
        # Let Qt close the editor before a filtered list can remove its row.
        QTimer.singleShot(0, panel, panel.sync)

    def sizeHint(self, option, index):
        return QSize(120, max(66, option.fontMetrics.height() + 45))

    def paint(self, painter, option, index):
        panel = self.parent().panel
        take = panel.rows[index.row()]
        r = option.rect.adjusted(2, 3, -2, -3)
        painter.save()
        painter.setClipRect(r)
        if panel.arrival.level and take["id"] in panel.arrivals:
            painter.setOpacity(1 - .85 * panel.arrival.level)
            painter.translate(0, 4 * panel.arrival.level)
        fill = theme.colors.field
        if option.state & QStyle.State_Selected:
            fill = theme.result_selection
        elif option.state & QStyle.State_MouseOver:
            fill = theme.colors.hover
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QColor(theme.colors.line))
        painter.setBrush(QColor(fill))
        painter.drawRoundedRect(r.adjusted(1, 1, -1, -1), theme.RADIUS, theme.RADIUS)
        painter.setRenderHint(QPainter.Antialiasing, False)
        if panel.can_reorder():
            icon("grip").paint(painter, QRect(r.x() + 3, r.center().y() - 8, 16, 16))
        text = r.adjusted(22, 4, -10, -29)
        selected = bool(option.state & QStyle.State_Selected)
        serial_width = 0
        if theme.signal:
            serial = f"{index.row() + 1:02}"
            chip = QRect(r.x() + 22, r.bottom() - 28, min(64, r.width() // 3), 23)
            serial_width = signal_graphics.number_chip(painter, chip, serial, active=selected)
            if selected:
                painter.fillRect(r.left() + 1, r.top() + 1, 2, r.height() - 2, QColor(theme.highlight))
        metrics = option.fontMetrics
        duration = f"{clip_duration(take):.3f} s"
        if take.get("compound"):
            icon("create").paint(painter, QRect(text.x(), text.center().y() - 7, 14, 14))
            text.adjust(17, 0, 0, 0)
        if take.get("loop"):
            icon("loop").paint(painter, QRect(text.x(), text.center().y() - 7, 14, 14))
            text.adjust(17, 0, 0, 0)
        if take.get("favorite"):
            icon("star_fill").paint(painter, QRect(text.x(), text.center().y() - 7, 14, 14))
            text.adjust(17, 0, 0, 0)
        painter.setPen(QColor(theme.colors.muted))
        painter.setFont(theme.numeric_font(self.parent()))
        painter.drawText(text, Qt.AlignRight | Qt.AlignVCenter, duration)
        text.adjust(0, 0, -painter.fontMetrics().horizontalAdvance(duration) - 8, 0)
        painter.setFont(option.font)
        painter.setPen(QColor(theme.colors.ink))
        painter.drawText(text, Qt.AlignVCenter, metrics.elidedText(take["label"], Qt.ElideMiddle, max(0, text.width())))
        peaks = panel.thumbnail(take)
        if theme.signal and panel.arrival.level and take["id"] in panel.arrivals:
            signal_graphics.scan(painter, r, 1 - panel.arrival.level)
        if len(peaks):
            inset = 22 + (serial_width + 8 if serial_width else 0)
            width = max(1, r.width() - inset - 10)
            frames = take["frames"]
            start = take["start"] * len(peaks) // frames
            end = (take["end"] * len(peaks) + frames - 1) // frames
            samples = peaks[start:end]
            if take.get("reverse"):
                samples = samples[::-1]
            samples = _waveform_amplitude_for_pixels(samples, samples, width)
            heights = (samples * (10 / max(float(samples.max()), 0.0001))).astype(int)
            y = r.bottom() - 17
            bright = take.get("status") != "Transferred" and (not theme.signal or selected)
            painter.setPen(QColor(theme.highlight if bright else theme.colors.muted))
            painter.drawLines(
                [QLine(r.x() + inset + i, y - h, r.x() + inset + i, y + h) for i, h in enumerate(heights.tolist())]
            )
        painter.restore()


class ClipList(QListWidget):
    def paintEvent(self, event):
        super().paintEvent(event)
        if theme.signal and not self.count():
            with QPainter(self.viewport()) as p:
                signal_graphics.standby(p, self.viewport().rect(), caption=False)

    def __init__(self, panel):
        super().__init__(panel)
        self.panel = panel
        self.reordering = False
        self.setItemDelegate(ClipDelegate(self))
        self.setMouseTracking(True)
        self.setSelectionMode(QListWidget.ExtendedSelection)
        self.setEditTriggers(QListWidget.NoEditTriggers)
        self.setUniformItemSizes(True)
        self.setDragDropMode(QListWidget.InternalMove)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setAccessibleName(tr("Clips · drag the handle to reorder or the waveform to a DAW"))

    def mousePressEvent(self, event):
        self.reordering = event.position().x() < 22 and self.panel.can_reorder()
        super().mousePressEvent(event)

    def startDrag(self, actions):
        if self.reordering:
            super().startDrag(actions)
        else:
            self.panel.deliver("drag")

    def dropEvent(self, event):
        if event.source() != self or not self.panel.can_reorder():
            event.ignore()
            return
        index = self.indexAt(event.position().toPoint())
        target = self.count()
        if index.isValid():
            target = index.row() + int(event.position().y() > self.visualRect(index).center().y())
        self.panel.reorder(target)
        # The transaction already moved the rows. Suppress QListWidget's second removal.
        event.ignore()

    def event(self, event):
        if event.type() == QEvent.ShortcutOverride and event.key() == Qt.Key_F2 and not event.modifiers():
            event.accept()
            return True
        return super().event(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_F2 and not event.modifiers():
            self.panel.rename()
        elif event.key() == Qt.Key_Delete and not event.isAutoRepeat():
            self.panel.delete_selected()
        elif event.key() in (Qt.Key_Return, Qt.Key_Enter):
            self.panel.play()
        else:
            super().keyPressEvent(event)


class ClipPanel(QWidget):
    def __init__(self, w):
        super().__init__()
        self.w = w
        self.rows = []
        self.last_add = []
        self._last_changes = -1
        self.images = OrderedDict()
        self.loader = SearchController(self)
        self.loader.thumbnails.connect(self.loaded)
        self.pending = {}
        self.timer = QTimer(self, singleShot=True, interval=12)
        self.timer.timeout.connect(self.load_thumbnails)
        self.undo_timer = QTimer(self, singleShot=True, interval=8000)
        self.undo_timer.timeout.connect(self.finish_undo)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 3, 4, 4)
        layout.setSpacing(5)
        bar = QHBoxLayout()
        self.groups = QComboBox()
        self.groups.setAccessibleName(tr("Clip list and destination"))
        self.groups.setMinimumContentsLength(6)
        self.groups.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.groups.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Fixed)
        self.groups.currentIndexChanged.connect(self.choose)
        bar.addWidget(self.groups, 1)
        for glyph, title, action in (
            ("plus", tr("New bin"), self.create),
            ("undock", tr("Manage clips"), lambda: show_picks(w)),
        ):
            control = button(glyph, title, 28)
            control.clicked.connect(action)
            bar.addWidget(control)
        self.delete_button = button("trash", tr("Delete selected clips (Delete)"), 28)
        self.delete_button.setEnabled(False)
        self.delete_button.clicked.connect(self.delete_selected)
        bar.addWidget(self.delete_button)
        layout.addLayout(bar)
        self.query = QLineEdit()
        self.query.setPlaceholderText(tr("Search clips…"))
        self.query.setClearButtonEnabled(True)
        self.query.textChanged.connect(self.reload)
        layout.addWidget(self.query)
        self.list = ClipList(self)
        self.arrivals = set()
        self.arrival = motion.Tween(self.list.viewport(), done=self.arrivals.clear)
        self.list.setObjectName("clipList")
        self.list.itemSelectionChanged.connect(
            lambda: self.delete_button.setEnabled(self.list.selectionModel().hasSelection())
        )
        self.list.doubleClicked.connect(self.play)
        self.list.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list.customContextMenuRequested.connect(self.context)
        layout.addWidget(self.list, 1)
        bottom = QHBoxLayout()
        w.bAddClip = QPushButton(tr("Add Clip"))
        w.bAddClip.clicked.connect(lambda: add_picks(w))
        bottom.addWidget(w.bAddClip)
        for label, action in (
            (tr("Export…"), lambda: self.deliver("export")),
            (tr("REAPER…"), lambda: self.deliver("reaper")),
        ):
            control = QPushButton(label)
            control.clicked.connect(action)
            bottom.addWidget(control)
        layout.addLayout(bottom)
        self.select_group(current_bin(w))

    def select_group(self, group):
        w = self.w
        w._settings["clip_target"] = group
        with QSignalBlocker(self.groups):
            self.groups.clear()
            self.groups.addItem(tr("All Clips"), None)
            self.groups.addItem(tr("Unsorted"), "")
            self.groups.addItem(tr("Favorites"), None)
            for name, collection in w.studio.bins():
                if (
                    name == "Spotting Bin"
                    and name != group
                    and not w.studio.conn.execute("SELECT 1 FROM picks WHERE bin=? LIMIT 1", (name,)).fetchone()
                ):
                    continue
                self.groups.addItem((tr("Collection · ") if collection else tr("Bin · ")) + name, name)
            self.groups.setCurrentIndex(self.groups.findData(group))
        self.query.clear()
        self.reload()

    def choose(self):
        group = self.groups.currentData()
        self.w._settings["clip_target"] = group or ""
        self.query.clear()
        self.sync()

    def showEvent(self, event):
        super().showEvent(event)
        self.reload()

    def sync(self):
        if getattr(self.w, "picks", None):
            self.w.picks.populate(current_bin(self.w))
        else:
            self.reload()

    def update_add_hint(self):
        destination = current_bin(self.w) or tr("Unsorted")
        self.w.bAddClip.setToolTip(shortcut_hint(self.w, tr("Add selection to {0}", destination), "add_clip"))
        self.groups.setToolTip(tr("Add clip to ") + destination)

    def reload(self):
        w = self.w
        if hasattr(w, "_audition") and (clip := w._audition.editing_clip):
            row = w.studio.conn.execute(
                "SELECT json_extract(data,'$.label') FROM picks WHERE id=? AND path=?", (clip["id"], clip["path"])
            ).fetchone()
            if row is None:
                w._audition.end_clip_edit()
            else:
                w.bUpdateClip.setToolTip(tr("Update Clip · {0}", row[0]))
        changes = w.studio.conn.total_changes
        if changes != self._last_changes and hasattr(w, "_search") and w.inp.text().strip():
            w._search.refresh_clips()
        self._last_changes = changes
        count = w.studio.conn.execute("SELECT count(*) FROM picks").fetchone()[0]
        w.ucsBrowser.tabs.setTabText(2, tr("Clips ({0})", count))
        self.update_add_hint()
        if not self.isVisible():
            return
        selected = {t["id"] for t in self.selected()}
        offset = self.list.verticalScrollBar().value()
        self.list.clear()
        self.rows = list(
            w.studio.picks(self.groups.currentData(), self.query.text(), starred=self.groups.currentIndex() == 2)
        )
        for take in self.rows:
            item = QListWidgetItem(take["label"], self.list)
            item.setFlags(item.flags() | Qt.ItemIsEditable)
            item.setToolTip(
                tr("{0} · {1} · {2}\nDrag handle to reorder · Drag waveform to DAW · F2 to rename", take['label'], take['bin'] or tr('Unsorted'), tr(take.get('status', 'Candidate')))
            )
            item.setSelected(take["id"] in selected)
        self.list.verticalScrollBar().setValue(offset)

    def added(self, group, inserted):
        self.last_add = inserted
        self.select_group(group)
        self.list.scrollToBottom()
        if inserted:
            if self.isVisible():
                self.arrivals.clear()
                self.arrivals.update(row[0] for row in inserted)
                self.arrival.to(0, motion.CONFIRM_MS, start=1.)
            else:
                tabs = self.w.ucsBrowser.tabs
                if tabs.isVisible():
                    tabs.confirm.to(0, motion.CONFIRM_MS, start=1.)
                else:
                    motion.emphasize(self.w.bToggleInfo)
        self.w.bUndoClip.show()
        self.undo_timer.start()
        self.w.statusBar().showMessage(tr("Added {0} to {1}", len(inserted), group or tr('Unsorted')), 2500)

    def finish_undo(self):
        self.w.bUndoClip.hide()
        self.last_add = []

    def undo(self):
        self.arrival.snap()
        self.arrivals.clear()
        try:
            self.w.studio.undo_add(self.last_add)
        except ValueError as exc:
            self.w.statusBar().showMessage(str(exc))
        self.finish_undo()
        self.sync()

    def create(self):
        name, accepted = QInputDialog.getText(self, tr("New bin"), tr("Name"))
        if accepted and name.strip():
            try:
                self.select_group(self.w.studio.create(name))
                self.sync()
            except sqlite3.IntegrityError:
                self.w.statusBar().showMessage(tr("Choose a different bin name."))

    def selected(self):
        return [self.rows[index.row()] for index in sorted(self.list.selectedIndexes(), key=lambda i: i.row())]

    def play(self):
        if items := self.selected():
            self.w._audition.play_take(items[0])

    def delete_selected(self):
        self.delete_clips(self.selected(), self)

    def delete_clips(self, items, parent):
        if not items:
            return
        target = tr("the selected clip") if len(items) == 1 else tr("the {0} selected clips", len(items))
        answer = QMessageBox.question(
            parent, tr("Delete clips"), tr("Delete {0}? Original audio files stay on disk.", target),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if answer != QMessageBox.Yes:
            return
        try:
            self.w.studio.delete_clips(items)
        except (sqlite3.Error, ValueError) as exc:
            self.w.statusBar().showMessage(str(exc), 5000)
            self.sync()
            return
        deleted = {item["id"] for item in items}
        if any(row[0] in deleted for row in self.last_add):
            self.finish_undo()
        if getattr(self.w, "picks", None):
            self.w.picks.table.clearSelection()
        self.sync()

    def rename(self):
        items = self.list.selectedItems()
        if len(items) == 1:
            self.list.editItem(items[0])

    def replace(self, take):
        self.w.studio.save([take], take["bin"], replace_ids=[take["id"]])
        self.sync()

    def context(self, position):
        from .layers import layer_actions

        items = self.selected()
        menu = ShortcutMenu(self) if theme.signal else QMenu(self)
        if len(items) == 1:
            from .loop_maker import open_loop_maker

            menu_section(menu, tr("Clip"))
            menu.addAction(menu_icon("edit"), tr("Rename\tF2"), self.rename)
            menu.addAction(menu_icon("adjust"), tr("Edit clip…"), lambda: self.edit(items[0]))
            menu.addAction(menu_icon("loop"), tr("Loop Maker…"), lambda: open_loop_maker(self.w, items[0]))
            favorite = items[0].get("favorite")
            menu.addAction(
                menu_icon("star_fill" if favorite else "star"), tr("Unfavorite") if favorite else tr("Favorite"),
                lambda: self.replace(dict(items[0], favorite=not favorite)),
            )
        layer_actions(menu, self.w, items, self.w)
        if items:
            menu_section(menu, tr("Organize"))
            destinations = menu.addMenu(menu_icon("folder_open"), tr("Move to"))
            destinations.setObjectName("contextMenu")
            for index in range(self.groups.count()):
                group = self.groups.itemData(index)
                if group is not None and any(t["bin"] != group for t in items):
                    destinations.addAction(
                        menu_icon("folder"), self.groups.itemText(index),
                        lambda checked=False, dest=group: self.move_to(items, dest),
                    )
            destinations.addAction(menu_icon("plus"), tr("New bin…"), lambda: self.move_to(items))
            menu.addAction(menu_icon("copy"), tr("Copy WAV files"), lambda: self.deliver("copy"))
            menu.addAction(menu_icon("clips"), tr("Manage clips…"), lambda: show_picks(self.w, items[0]["bin"]))
            menu.addSeparator()
            label = tr("Delete clip…") if len(items) == 1 else tr("Delete selected clips…")
            menu.addAction(menu_icon("trash"), label + "\tDel", lambda: self.delete_clips(items, self))
        menu.exec(self.list.viewport().mapToGlobal(position))
        menu.deleteLater()

    def move_to(self, items, group=None):
        create = group is None
        if create:
            name, accepted = QInputDialog.getText(self, tr("Move to new bin"), tr("Name"))
            if not accepted or not name.strip():
                return
            group = name.strip()
        try:
            self.w.studio.move_clips(items, group, create=create)
        except (sqlite3.Error, ValueError) as exc:
            self.w.statusBar().showMessage(str(exc), 4000)
            return
        self.finish_undo()
        self.select_group(group)
        self.sync()

    def edit(self, take):
        if edit_take(self.w, take):
            self.replace(take)

    def can_reorder(self):
        return self.groups.currentData() is not None and not self.query.text().strip()

    def reorder(self, target):
        moving = {item["id"] for item in self.selected()}
        ids = [take["id"] for take in self.rows]
        first = [key for key in ids[:target] if key not in moving]
        last = [key for key in ids[target:] if key not in moving]
        try:
            self.w.studio.reorder(self.groups.currentData(), first + [key for key in ids if key in moving] + last)
        except ValueError as exc:
            self.w.statusBar().showMessage(str(exc))
        self.sync()

    def deliver(self, kind):
        items = self.selected()
        if kind in ("copy", "drag"):
            done = transfer_clips(self.w, self.list, items, kind == "drag")
        elif items or self.rows:
            dialog = export_dialog if kind == "export" else reaper_dialog
            done = dialog(self.w, items or self.rows)
        else:
            return
        if done:
            mark_transferred(self.w, done)
            self.sync()

    def thumbnail(self, take):
        key = normalize_path(take["path"])
        if key not in self.images:
            self.images[key] = []
            self.pending[key] = take
            self.timer.start()
        self.images.move_to_end(key)
        return self.images[key]

    def load_thumbnails(self):
        databases = self.w.dbmgr.library_paths()
        batches = {}
        for take in self.pending.values():
            source = take.get("database")
            paths = [source] if source in databases else databases
            for db in paths:
                batches.setdefault(db, []).append(take["path"])
        self.pending.clear()
        self.loader.request_thumbnails(batches)

    def loaded(self, generation, images):
        for path, data in images.items():
            self.images[path] = _waveform_arrays(data)[0]
        while len(self.images) > 256:
            self.images.popitem(last=False)
        self.list.viewport().update()


def toggle_clips(w):
    browser = w.ucsBrowser
    if browser.tabs.currentIndex() == 2 and w.infoPanel.isVisible():
        browser.tabs.setCurrentIndex(0)
    else:
        w.bToggleInfo.setChecked(True)
        browser.tabs.setCurrentIndex(2)
