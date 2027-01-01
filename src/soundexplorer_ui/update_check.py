"""One update session survives closing and reopening the settings dialog."""

import threading

from PySide6.QtCore import QObject, Qt, Signal, Slot
from PySide6.QtWidgets import QApplication, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .i18n import tr


class UpdateSession(QObject):
    changed = Signal()
    completed = Signal(str, object, bool)

    def __init__(self, parent):
        super().__init__(parent)
        self.started = False
        self.cleanup_started = False
        self.busy = False
        self.message = ""
        self.offer = None
        self.dialog = None
        self._failed_offer = None
        self._error = ""
        self.check_failed = False
        self.completed.connect(self._finish, Qt.QueuedConnection)

    def check_on_startup(self):
        # A manual check before the timer fires already satisfies this launch.
        if not self.started and not self.offer:
            self.start()

    def cleanup_on_startup(self):
        if self.cleanup_started:
            return
        self.cleanup_started = True

        def cleanup():
            from soundexplorer_services.update_install import cleanup_previous_update

            cleanup_previous_update()

        threading.Thread(target=cleanup, daemon=True, name="SoundExplorer update cleanup").start()

    @Slot()
    def start(self):
        if self.busy or self.dialog is not None:
            return
        self.started = True
        self.busy = True
        self.message = tr("Checking COS and GitHub…")
        self.changed.emit()
        threading.Thread(target=self._run, daemon=True, name=tr("SoundExplorer update")).start()

    def _run(self):
        from soundexplorer_services import updates

        next_offer = None
        failed = False
        try:
            release, sources = updates.check()
            via = tr(" and ").join(sources)
            if release.phase() == "available":
                next_offer = (release, sources)
                message = tr("Version {0} available · {1:.1f} MiB", release.version, release.size / 1048576)
            elif release.phase() == "obsolete":
                message = tr("The published version is older. No download offered.")
            else:
                message = tr("Version {0} is current on {1}.", release.version, via)
        except updates.UpdateError as exc:
            failed = True
            message = str(exc)
        except Exception:
            failed = True
            message = tr("Could not check for updates. Try again later.")
        try:
            self.completed.emit(message, next_offer, failed)
        except RuntimeError:
            pass  # QApplication already shut down.

    @Slot(str, object, bool)
    def _finish(self, message, offer, failed=False):
        self.busy = False
        self.check_failed = failed
        self.message = message
        if not failed:
            self.offer = offer
            self._failed_offer = None
            self._error = ""
        elif self.offer:
            self.message += tr(" Last verified version: {0}.", self.offer[0].version)
        self.changed.emit()

    @property
    def install_error(self):
        return self._error if self.offer and self._failed_offer is self.offer else ""

    def set_install_error(self, message):
        self._failed_offer = self.offer if message else None
        self._error = message
        self.changed.emit()

    def review(self, owner):
        if not self.offer or self.busy:
            return
        from .update_dialog import UpdateDialog

        if self.dialog is None:
            self.dialog = UpdateDialog(owner, self.offer)
            self.dialog.finished.connect(self._dismissed)
            if self.install_error:
                self.dialog.fail(self.install_error)
            self.dialog.open()

    @Slot()
    def _dismissed(self):
        self.dialog = None


def update_session():
    app = QApplication.instance()
    if not hasattr(app, "_soundexplorer_updates"):
        app._soundexplorer_updates = UpdateSession(app)
    return app._soundexplorer_updates


class UpdateCapsule(QPushButton):
    def __init__(self, window):
        super().__init__(tr("Update"), window)
        self.setObjectName("updateCapsule")
        self.session = update_session()
        self.gap = QWidget(window)
        self.gap.setFixedWidth(8)
        self.clicked.connect(lambda: self.session.review(window))
        self.session.changed.connect(self.refresh)
        self.refresh()

    @Slot()
    def refresh(self):
        if self.session.offer:
            label = tr("Review SoundExplorer {0} update", self.session.offer[0].version)
            self.setAccessibleName(label)
            self.setToolTip(label)
        self.setVisible(bool(self.session.offer))
        self.gap.setVisible(bool(self.session.offer))


class UpdateCheck(QWidget):
    def __init__(self):
        super().__init__()
        self.session = update_session()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.button = QPushButton()
        self.check_again = QPushButton(tr("Check again"))
        self.check_again.setAutoDefault(False)
        self.check_again.clicked.connect(self._check)
        self.details = QLabel()
        self.details.setObjectName("secondary")
        self.details.setTextFormat(Qt.PlainText)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.details.setWordWrap(True)
        actions = QHBoxLayout()
        actions.addWidget(self.button)
        actions.addWidget(self.check_again)
        layout.addLayout(actions)
        layout.addWidget(self.details)
        self.button.setAutoDefault(False)
        self.button.clicked.connect(self._clicked)
        self.requested = False
        self.session.changed.connect(self.refresh)
        self.refresh()

    def _clicked(self):
        if self.session.offer:
            self.session.review(self.window())
        else:
            self._check()

    def _check(self):
        if not self.session.busy and self.session.dialog is None:
            self.requested = True
            self.session.start()

    @Slot()
    def refresh(self):
        self.button.setText(tr("Review update") if self.session.offer else tr("Check for updates"))
        self.button.setEnabled(not self.session.busy)
        self.check_again.setVisible(bool(self.session.offer))
        self.check_again.setEnabled(not self.session.busy)
        details = "\n".join(filter(None, (self.session.message, self.session.install_error)))
        self.details.setText(details)
        self.details.setVisible(bool(details))
        if self.requested and not self.session.busy:
            self.requested = False
            if self.session.offer and not self.session.check_failed and self.isVisible():
                self.session.review(self.window())
