"""A version-specific update review, loaded on demand, independent of startup and media workers."""

import threading

from PySide6.QtCore import QStandardPaths, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_core import __version__
from soundexplorer_services import update_install, updates

from .i18n import tr
from .update_check import update_session
from .update_progress import UpdateProgress, label


def notes_area(lines):
    scroll = QScrollArea()
    scroll.setObjectName("updateNotes")
    scroll.setWidgetResizable(True)
    scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
    body = QWidget()
    body.setObjectName("updateBody")
    notes = QVBoxLayout(body)
    notes.setContentsMargins(0, 2, 14, 6)
    notes.setSpacing(12)
    for text in lines or (tr("A new version of SoundExplorer is available."),):
        if text.startswith("## "):
            notes.addWidget(label(text[3:], "supportHeading"))
            continue
        item = label(text, "guideBody")
        item.setTextInteractionFlags(Qt.TextSelectableByMouse)
        notes.addWidget(item)
    notes.addStretch()
    scroll.setWidget(body)
    return scroll


class UpdateDialog(QDialog):
    changed = Signal(str, object)
    completed = Signal(str, object)

    def __init__(self, owner, offer):
        super().__init__(owner, Qt.Dialog | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setAttribute(Qt.WA_DeleteOnClose)
        self.setWindowTitle(tr("Software Update"))
        self.offer = offer
        self.session = update_session()
        self.release, self.sources = offer
        self.busy = False
        self.stop = threading.Event()
        self.changed.connect(self.show_progress)
        self.completed.connect(self.complete)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        shade = QFrame()
        shade.setObjectName("updateOverlay")
        root.addWidget(shade)
        center = QVBoxLayout(shade)
        center.setContentsMargins(14, 14, 14, 14)
        self.panel = QFrame()
        self.panel.setObjectName("updatePanel")
        center.addWidget(self.panel, 0, Qt.AlignCenter)
        em = self.fontMetrics().height()
        self.panel.setFixedWidth(min(owner.width() - 32, max(520, em * 30)))
        self.panel.setFixedHeight(min(owner.height() - 32, max(320, em * 16 + min(200, len(self.release.changelog) * 40))))
        box = QVBoxLayout(self.panel)
        box.setContentsMargins(24, 21, 24, 20)
        box.setSpacing(12)
        box.addWidget(label(f"SoundExplorer {self.release.version}", "updateVersion"))
        box.addWidget(label(
            tr("Current version {0}   ·   Windows x64   ·   {1:.1f} MiB", __version__, self.release.size / 1048576), "secondary"
        ))
        divider = QFrame()
        divider.setObjectName("supportDivider")
        divider.setFixedHeight(1)
        box.addWidget(divider)
        box.addWidget(label(tr("What’s new"), "supportHeading"))
        self.notes = notes_area(self.release.changelog)
        box.addWidget(self.notes, 1)
        self.progress = UpdateProgress()
        self.progress.hide()
        box.addWidget(self.progress)
        self.error = label("", "warning")
        self.error.hide()
        box.addWidget(self.error)
        buttons = QHBoxLayout()
        buttons.setSpacing(10)
        buttons.addStretch()
        self.later = QPushButton(tr("Later"))
        self.later.setAutoDefault(False)
        self.later.clicked.connect(self.reject)
        buttons.addWidget(self.later)
        self.confirm = QPushButton(tr("Restart && Update"))
        self.confirm.setObjectName("primary")
        self.confirm.setAutoDefault(False)
        self.confirm.clicked.connect(self.begin)
        buttons.addWidget(self.confirm)
        box.addLayout(buttons)
        self.later.setFocus()

    def showEvent(self, event):
        owner = self.parentWidget()
        self.setGeometry(owner.geometry())
        super().showEvent(event)

    def mousePressEvent(self, event):
        if not self.busy and not self.panel.rect().contains(self.panel.mapFromGlobal(event.globalPosition().toPoint())):
            self.reject()
        else:
            super().mousePressEvent(event)

    def reject(self):
        if self.busy:
            self.stop.set()
            self.later.setEnabled(False)
            self.show_progress(tr("Cancelling…"), None)
            return
        self.stop.set()
        super().reject()

    @Slot()
    def begin(self):
        if self.busy:
            return
        owner = self.parentWidget()
        if isinstance(owner, QDialog):
            # Save any edits in the open Settings dialog before returning control to the workspace.
            window = owner.parentWidget()
            self.accept()
            owner.accept()
            if owner.result() == QDialog.Accepted:
                session = window.updateCapsule.session
                offer = self.offer

                def resume():
                    if not window._closing and session.offer is offer:
                        session.review(window)
                        session.dialog.begin()

                QTimer.singleShot(0, window, resume)
            return
        if owner._closing or owner.updateCapsule.session.offer is not self.offer:
            self.reject()
            return
        self.busy = True
        self.session.set_install_error("")
        self.later.setEnabled(True)
        self.stop.clear()
        self.confirm.hide()
        self.error.hide()
        self.later.setText(tr("Cancel"))
        self.progress.show()
        self.show_progress(tr("Preparing download…"), None)
        self.start_job("download")

    def start_job(self, job):
        preferences = self.parentWidget()._settings
        settings = {k: preferences[k] for k in update_install.THEME_KEYS if k in preferences}
        threading.Thread(target=self.run, args=(job, settings), daemon=True, name=tr("SoundExplorer update")).start()

    def run(self, job, settings):
        handoff = None
        error = ""
        try:
            update_install.check_host()
            root = update_install.update_root()
            with update_install.cache_access(root):
                if job == "download":
                    updates.prepare_installer(
                        self.release, self.sources, root,
                        QStandardPaths.writableLocation(QStandardPaths.DownloadLocation),
                        self.changed.emit, self.stop.is_set,
                    )
                else:
                    handoff = update_install.stage_helper(self.release, settings, self.stop.is_set)
        except updates.Cancelled:
            pass
        except updates.UpdateError as exc:
            error = str(exc)
        except Exception:
            error = tr("Could not prepare the update. Check available storage and try again.")
        try:
            self.completed.emit(error, handoff)
        except RuntimeError:
            if handoff:
                handoff.finish(False)

    @Slot(str, object)
    def show_progress(self, text, received):
        if not self.stop.is_set() or text == tr("Cancelling…"):
            self.progress.display(text, received, self.release.size)

    def fail(self, message):
        self.busy = False
        self.stop.clear()
        if self.session.offer is self.offer and self.session.install_error != message:
            self.session.set_install_error(message)
        self.later.setEnabled(True)
        self.progress.hide()
        self.error.setText(message)
        self.error.show()
        self.confirm.setText(tr("Retry"))
        self.confirm.show()
        self.later.setText(tr("Later"))

    @Slot(str, object)
    def complete(self, error, handoff):
        window = self.parentWidget()
        if self.stop.is_set() or window._closing:
            if handoff:
                handoff.finish(False)
            self.busy = False
            self.reject()
        elif error:
            self.fail(error)
        elif handoff is None:
            self.show_progress(tr("Preparing to restart…"), None)
            self.start_job("install")
        elif handoff.process.poll() is not None:
            handoff.finish(False)
            self.fail(tr("The update helper closed. Please retry."))
        else:
            window._lifecycle.prepare_update(handoff, self)
