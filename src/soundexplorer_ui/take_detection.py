"""Automatic and manual Take detection presets for Region settings."""

from PySide6.QtWidgets import QComboBox

from soundexplorer_core.events import REGION_PRESETS, RegionSettings

from .i18n import tr


class DetectionPreset(QComboBox):
    def __init__(self):
        super().__init__()
        self.addItem(tr("Automatic"))
        for label, params in REGION_PRESETS:
            self.addItem(tr(label), params)
        self.addItem(tr("Custom"))

    def automatic(self):
        return self.currentIndex() == 0

    def select(self, settings):
        if settings.mode == "auto":
            self.setCurrentIndex(0)
        else:
            self.setCurrentIndex(next((i for i, (_, params) in enumerate(REGION_PRESETS, 1)
                                       if RegionSettings(*params) == settings), self.count() - 1))

    def custom(self):
        self.setCurrentIndex(self.count() - 1)
