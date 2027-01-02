import json
import logging
import os
from collections import defaultdict
from html import escape
from pathlib import Path

import sounddevice as sd
from PySide6.QtCore import QByteArray, QEvent, QSize, Qt, QThreadPool, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from soundexplorer_core import __version__
from soundexplorer_core.events import RegionSettings
from soundexplorer_core.runtime import RuntimePaths
from soundexplorer_core.safety import error_code
from soundexplorer_services.mcp_install import (
    CODEX,
    HARNESS,
    InstallError,
    config_path,
    inspect_mcp,
    install_mcp,
    server_config,
)
from soundexplorer_services.preferences import DEFAULT_FONT_FAMILY, DEFAULT_FONT_SIZE
from soundexplorer_services.reaper_install import BRIDGE, BridgeInstallError, configure_startup, resource_folder
from soundexplorer_services.update_policy import GITHUB

from . import theme
from .controls import AccentCheckBox, ElidedLabel, SettingsAction
from .i18n import is_chinese, tr
from .icons import icon
from .shortcut_page import ShortcutPage
from .signal_preview import SignalPreview
from .studio_controls import DragDoubleSpinBox, DragSpinBox
from .ui_text import draw_ui_label
from .update_check import UpdateCheck


def _classify_host_api(name):
    nl = name.lower()
    if "asio" in nl:
        return "asio"
    if "wasapi" in nl:
        return "wasapi"
    if "directsound" in nl or "direct sound" in nl:
        return "directsound"
    return "other"


def _build_audio_systems():
    """Returns [(api_index, display_name, api_type, [(dev_idx, dev_name, dev_info)...])]"""
    systems = []
    try:
        apis = sd.query_hostapis()
        all_devs = sd.query_devices()
        for ai, api in enumerate(apis):
            out = [
                (di, all_devs[di]["name"], all_devs[di])
                for di in api.get("devices", [])
                if di < len(all_devs) and all_devs[di]["max_output_channels"] > 0
            ]
            if out:
                t = _classify_host_api(api["name"])
                display = {"asio": "ASIO", "wasapi": "WASAPI", "directsound": "DirectSound"}.get(t, api["name"])
                systems.append((ai, display, t, out))
    except Exception as e:
        logging.warning("Audio device discovery failed (%s)", error_code(e))
    return systems


def _resolve_audio_device(settings):
    descriptor = settings.get("audio_device_descriptor") or {}

    def wasapi_default(devices, apis):
        for api in apis:
            if _classify_host_api(str(api["name"])) != "wasapi":
                continue
            index = int(api.get("default_output_device", -1))
            if 0 <= index < len(devices) and devices[index]["max_output_channels"] > 0:
                return index
        return None

    try:
        devices = sd.query_devices()
        apis = sd.query_hostapis()
        if descriptor.get("name"):
            for index, device in enumerate(devices):
                if device["max_output_channels"] <= 0:
                    continue
                api_type = _classify_host_api(str(apis[int(device["hostapi"])]["name"]))
                if str(device["name"]) == descriptor.get("name") and api_type == descriptor.get("host_api"):
                    return index, ""
        fallback = settings.get("audio_device")
        if (
            not descriptor.get("name")
            and fallback is not None
            and 0 <= int(fallback) < len(devices)
            and devices[int(fallback)]["max_output_channels"] > 0
        ):
            return int(fallback), ""
        preferred = wasapi_default(devices, apis)
    except Exception as error:
        return None, tr("Saved output device is unavailable ({0}). Using the system default.", error_code(error))
    if descriptor or settings.get("audio_device") is not None:
        return (
            preferred,
            tr("Saved output device is unavailable; using the WASAPI default.")
            if preferred is not None
            else tr("Saved output device is unavailable; using the system default."),
        )
    return preferred, ""


def note(text, name="secondary"):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setObjectName(name)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def form_for(layout, title):
    layout.addWidget(note(title, "preferencesHeading"))
    group = QWidget()
    group.setObjectName("preferencesCard")
    group.setAccessibleName(title)
    form = QFormLayout(group)
    form.setContentsMargins(16, 14, 16, 14)
    form.setSpacing(12)
    form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
    form.setRowWrapPolicy(QFormLayout.WrapLongRows)
    layout.addWidget(group)
    return form


class AudioSettingsWidget(QWidget):
    def __init__(self, settings, parent=None, *, status=None):
        super().__init__(parent)
        self._systems = _build_audio_systems()
        self._devices = {
            idx: (kind, name, info) for _, _, kind, devices in self._systems for idx, name, info in devices
        }
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(14)
        form = form_for(layout, tr("Output preferences"))
        self.cbSys = QComboBox()
        self.cbSys.addItem(tr("Automatic"), None)
        for api, display, _, _ in self._systems:
            self.cbSys.addItem(display, api)
        form.addRow(tr("Audio system"), self.cbSys)
        self.cbOutput = QComboBox()
        self.cbOutput.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.cbOutput.setMinimumContentsLength(12)
        form.addRow(tr("Device"), self.cbOutput)
        self.cbBuf = QComboBox()
        requested = settings.get("audio_buffer_size", 512)
        for n in sorted({32, 64, 128, 256, 512, 1024, 2048, 4096, 8192, requested}):
            self.cbBuf.addItem(tr("{0} frames", n), n)
        self.cbBuf.setCurrentIndex(self.cbBuf.findData(requested))
        form.addRow(tr("Requested buffer"), self.cbBuf)
        self.lblLat = theme.audio_readout(note(""))
        form.addRow(tr("Block duration"), self.lblLat)
        self.deviceNote = note("")
        form.addRow(self.deviceNote)
        self._automatic = self._default_output()
        self._restore(settings)
        self.mark_applied()
        self.cbSys.currentIndexChanged.connect(self._outputs)
        self.cbOutput.currentIndexChanged.connect(self._duration)
        self.cbBuf.currentIndexChanged.connect(self._duration)

        form = form_for(layout, tr("Output stream  ·  read only"))
        if not status:
            form.addRow(note(tr("No open stream. Play a sound to see the output format and driver latency.")))
        else:
            index = status["device"]
            device = self._devices.get(index)
            name = device[1] if device else tr("Device {0}", index) if index is not None else tr("Default output")
            form.addRow(tr("Device"), note(name, "product"))
            stream_format = QLabel(tr("{0:g} Hz  ·  {1} ch", status['rate'], status['channels']))
            form.addRow(tr("Stream format"), theme.audio_readout(stream_format))
            form.addRow(tr("Requested buffer"), QLabel(tr("{0} frames", status["requested"])))
            latency = status["latency"]
            form.addRow(
                tr("Driver latency"),
                QLabel(f"{latency * 1000:.2f} ms" if latency is not None and latency >= 0 else tr("Unavailable")),
            )
        form.addRow(
            note(
                tr("The output uses the device rate. Channel count follows the source and device capacity. Block duration excludes driver and hardware delays.")
            )
        )

    def _restore(self, settings):
        saved = settings.get("audio_device_descriptor") or {}
        idx = settings.get("audio_device")
        if saved.get("name"):
            idx = next(
                (
                    i
                    for i, (kind, name, _) in self._devices.items()
                    if (kind, name) == (saved.get("host_api"), saved["name"])
                ),
                None,
            )
        for api, _, _, devices in self._systems:
            if any(i == idx for i, _, _ in devices):
                self.cbSys.setCurrentIndex(self.cbSys.findData(api))
                break
        self._outputs(refresh=False)
        if idx in self._devices:
            self.cbOutput.setCurrentIndex(self.cbOutput.findData(idx))
        elif saved.get("name") or settings.get("audio_device") is not None:
            self.cbSys.addItem(tr("Saved device unavailable"), -1)
            self.cbSys.setCurrentIndex(self.cbSys.count() - 1)
            self.cbOutput.clear()
            self.cbOutput.addItem(saved.get("name") or tr("Device {0}", idx), None)
        self._duration()

    def _default_output(self):
        index, _ = _resolve_audio_device({})
        if index in self._devices:
            return self._devices[index][2]
        if self._devices:
            try:
                return sd.query_devices(kind="output")
            except (TypeError, ValueError, sd.PortAudioError):
                pass
        return {}

    def _outputs(self, _index=None, *, refresh=True):
        api = self.cbSys.currentData()
        self.cbOutput.blockSignals(True)
        self.cbOutput.clear()
        self.cbOutput.setEnabled(api is not None and api != -1)
        if api is None:
            self.cbOutput.addItem(self._automatic.get("name") or tr("System default"), None)
        elif api == -1:
            self.cbOutput.addItem(tr("Saved device unavailable"), None)
        else:
            for a, _, _, devices in self._systems:
                if a == api:
                    for idx, name, _ in devices:
                        self.cbOutput.addItem(name, idx)
        self.cbOutput.blockSignals(False)
        if refresh:
            self._duration()

    def _duration(self):
        if self.cbOutput.currentIndex() < 0:
            return
        self.cbOutput.setToolTip(self.cbOutput.currentText())
        api = self.cbSys.currentData()
        index = self.cbOutput.currentData()
        info = self._devices[index][2] if index in self._devices else self._automatic
        rate = float(info.get("default_samplerate") or 0)
        frames = self.cbBuf.currentData()
        self.lblLat.setText(
            tr("{0:.2f} ms at {1:g} Hz (theoretical)", frames * 1000 / rate, rate) if rate else tr("Device rate unavailable")
        )
        self.deviceNote.setText(
            tr("Saved device unavailable. Using automatic output. Select another system to change it.")
            if api == -1
            else tr("The driver may adjust the buffer. Manage ASIO hardware settings in the driver panel.")
            if self.cbSys.currentText() == "ASIO"
            else tr("Automatic prefers the WASAPI default, then the system default.")
            if api is None
            else tr("The driver may adjust the requested buffer size.")
        )

    def _selection(self):
        return self.cbSys.currentData(), self.cbOutput.currentData()

    def mark_applied(self):
        self._initial = self._selection()

    def gather(self):
        result = {"audio_buffer_size": self.cbBuf.currentData()}
        api, idx = self._selection()
        if api == -1 or self._initial == self._selection():
            return result
        descriptor = {}
        if idx is not None:
            kind, name, _ = self._devices[idx]
            descriptor = dict(host_api=kind, name=name, index=idx)
        result.update(
            audio_system=self.cbSys.currentText() if api is not None else "",
            audio_device=idx,
            audio_device_descriptor=descriptor,
            audio_asio_driver=self.cbOutput.currentText() if self.cbSys.currentText() == "ASIO" else "",
        )
        return result


class McpClientRow(QWidget):
    inspected = Signal(object)

    def __init__(self, client, paths):
        super().__init__()
        self.client = client
        self.paths = paths
        self.registration = None
        self.checking = False
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(4)
        grid.setColumnStretch(1, 1)
        heading = QHBoxLayout()
        heading.setSpacing(10)
        title = note(client, "product")
        title.setWordWrap(False)
        heading.addWidget(title)
        self.status = note(tr("Checking…"))
        heading.addWidget(self.status, 1)
        self.action = QPushButton()
        self.action.setAutoDefault(False)
        self.action.setMinimumWidth(88)
        server = server_config(paths)
        self.action.setToolTip(server["args"][0] if "args" in server else server["command"])
        self.action.hide()
        self.action.clicked.connect(self.apply)
        heading.addWidget(self.action)
        grid.addLayout(heading, 0, 0, 1, 2)
        self.server_label = note(tr("Server"))
        self.server = ElidedLabel()
        self.server.setObjectName("secondary")
        grid.addWidget(self.server_label, 1, 0)
        grid.addWidget(self.server, 1, 1)
        config = ElidedLabel()
        config.setObjectName("secondary")
        config.setText(str(config_path(client)))
        grid.addWidget(note(tr("Config")), 2, 0)
        grid.addWidget(config, 2, 1)
        self.detail = note("", "warning")
        self.detail.hide()
        grid.addWidget(self.detail, 3, 0, 1, 2)
        self.feedback = note("", "product")
        self.feedback.hide()
        grid.addWidget(self.feedback, 4, 0, 1, 2)
        self.inspected.connect(self.display, Qt.QueuedConnection)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.ActivationChange and self.isVisible() and self.isActiveWindow():
            self.refresh()

    def refresh(self):
        if self.checking:
            return
        self.checking = True
        self.action.setEnabled(False)
        QThreadPool.globalInstance().start(self._read_registration)

    def _read_registration(self):
        state = inspect_mcp(self.client, self.paths)
        try:
            self.inspected.emit(state)
        except RuntimeError:
            pass  # The settings window closed while reading the client profile.

    @Slot(object)
    def display(self, state):
        self.checking = False
        if state != self.registration:
            self.feedback.hide()
        self.registration = state
        status = tr(state.status)
        if state.version:
            status += f"  ·  v{state.version}"
        elif state.server_path and state.action != "Repair":
            status += tr("  ·  Version unknown")
        self.status.setText(status)
        self.server_label.setVisible(bool(state.server_path))
        self.server.setVisible(bool(state.server_path))
        self.server.setText(state.server_path)
        self.detail.setText(tr(state.message))
        self.detail.setVisible(bool(state.message))
        self.action.setText(tr(state.action))
        self.action.setAccessibleName(tr("{0} MCP for {1}", tr(state.action), self.client))
        self.action.setEnabled(bool(state.action))
        self.action.setVisible(bool(state.action))
        self.updateGeometry()

    def apply(self):
        self.feedback.hide()
        result = None
        try:
            result = install_mcp(self.client, self.paths, expected=self.registration)
        except InstallError as error:
            message = str(error)
        self.display(inspect_mcp(self.client, self.paths))
        if result is not None:
            if self.registration.status != "Installed":
                return
            message = tr("{0}. Restart {1} to load the MCP server.", tr(result), self.client)
        if message != self.registration.message:
            self.feedback.setText(message)
            self.feedback.show()
            self.updateGeometry()


class _NavigationDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        item = QStyleOptionViewItem(option)
        self.initStyleOption(item, index)
        view = item.widget
        style = view.style()
        rect = style.subElementRect(QStyle.SE_ItemViewItemText, item, view)
        margin = style.pixelMetric(QStyle.PM_FocusFrameHMargin, item, view) + 1
        rect.adjust(margin, 0, -margin, 0)
        text = item.fontMetrics.elidedText(item.text, item.textElideMode, max(0, rect.width()))
        # Keep the existing icon, focus and selection painting at the native positions.
        item.text = ""
        style.drawControl(QStyle.CE_ItemViewItem, item, painter, view)
        ink, surface = theme.colors.ink, theme.colors.surface
        if item.state & QStyle.State_Selected:
            ink, surface = theme.highlight, theme.selection
        elif item.state & QStyle.State_MouseOver:
            surface = theme.colors.hover
        painter.save()
        try:
            painter.setFont(item.font)
            draw_ui_label(painter, rect, text, Qt.AlignLeft | Qt.AlignVCenter | Qt.TextSingleLine, ink, surface)
        finally:
            painter.restore()


class SettingsDialog(QDialog):
    applied = Signal()

    def __init__(self, settings, parent=None, *, paths=None, persist=None, active=None):
        super().__init__(parent)
        self.setWindowTitle(tr("Settings"))
        self.setAccessibleName(tr("Settings"))
        # One native caption owns both the idle and hovered close glyph.
        if QApplication.platformName() == "windows":
            self.setWindowFlags(Qt.Dialog | Qt.CustomizeWindowHint | Qt.WindowTitleHint | Qt.WindowCloseButtonHint)
        self.setMinimumSize(690, 440)
        screen = self.screen().availableGeometry()
        self.resize(min(820, screen.width() - 36), min(700, screen.height() - 72))
        geometry = settings.get("settings_geometry")
        if isinstance(geometry, str) and len(geometry) <= 1024:
            self.restoreGeometry(QByteArray.fromBase64(geometry.encode("utf-8")))
        self.settings = dict(settings)
        self.persist = persist
        self.paths = paths or RuntimePaths.discover()
        self.active = active or settings
        self.restart = False
        self.fields = {}
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.body = QWidget()
        body = QHBoxLayout(self.body)
        body.setContentsMargins(12, 12, 12, 12)
        body.setSpacing(10)
        outer.addWidget(self.body, 1)
        self.nav = QListWidget()
        self.nav.setObjectName("settingsNav")
        self.nav.setItemDelegate(_NavigationDelegate(self.nav))
        self.nav.setAccessibleName(tr("Settings categories"))
        self.nav.setIconSize(QSize(17, 17))
        self.nav.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.ensurePolished()
        self.nav.setFixedWidth(max(160, self.fontMetrics().horizontalAdvance(tr("Integrations")) + 68))
        self.pages = QStackedWidget()
        body.addWidget(self.nav)
        pane = QWidget()
        pane.setObjectName("settingsPane")
        content = QVBoxLayout(pane)
        content.setContentsMargins(1, 10, 1, 1)
        content.setSpacing(0)
        content.addWidget(self.pages, 1)
        body.addWidget(pane, 1)
        self.nav.currentRowChanged.connect(self.pages.setCurrentIndex)
        layout = self._page(tr("General"), "settings")
        form = form_for(layout, tr("Workspace"))
        self.cbLanguage = self._combo(
            form, "language", "Language / 语言", [("English", "en"), ("简体中文", "zh_CN")]
        )
        self.cbLanguage.currentIndexChanged.connect(self._restart_notice)
        self.chkLibBar = self._check(form, "show_lib_bar", tr("Show the library manager button"))
        self.chkReduceMotion = self._check(
            form, "reduce_motion", tr("Reduce motion"), not settings.get("show_glow_effect", True)
        )
        self.chkReduceMotion.setToolTip(
            tr("Reduce interface animations and highlights. Playback stays in sync. Windows animation settings also apply.")
        )
        form = form_for(layout, tr("Background analysis"))
        self.chkGpuAnalysis = self._check(form, "enable_gpu_analysis", tr("Use GPU acceleration"))
        self.chkGpuAnalysis.setToolTip(
            tr("Keep a compatible OpenCL GPU ready for true peaks, spectrum, loudness and harmonicity. "
            "Short clips and unsupported devices use the CPU.")
        )
        gpu = getattr(getattr(parent, "_work", None), "gpu_analysis", None)
        if getattr(gpu, "device_name", None):
            self.chkGpuAnalysis.setToolTip(
                tr("Analysis device · {0}", gpu.device_name) + "\n" + self.chkGpuAnalysis.toolTip()
            )
        layout = self._page(tr("Audio"), "volume")
        player = getattr(parent, "player", None)
        self.audioPanel = AudioSettingsWidget(settings, status=player.output_status() if player else None)
        layout.addWidget(self.audioPanel)
        layout = self._page(tr("Playback"), "play")
        form = form_for(layout, tr("Preview"))
        self.chkAuto = self._check(form, "auto_play", tr("Play automatically on selection"))
        self.chkAuto.setToolTip(tr("Play files when selecting in List or sweeping across points in Space."))
        self.chkProgressBar = self._check(form, "show_progress_bar", tr("Show progress below the waveform"), False)
        form = form_for(layout, tr("Monitoring"))
        self.matchTarget = self._number(form, "match_target", tr("Match Target"), -60, -6, 1, -20.0, " dB")
        self.matchTarget.setToolTip(tr("Target level when Match is on in the transport"))
        self.includeLfe = self._check(form, "include_lfe", tr("Include LFE in stereo mix"), False)
        layout = self._page(tr("Waveform"), "analyzer")
        form = form_for(layout, tr("Display"))
        self.chkSpectral = self._check(form, "enable_spectral_colors", tr("Use spectral colors"))
        self.chkSpectral.setToolTip(tr("Color follows frequency content. Turn off for a single waveform color."))
        layout = self._page(tr("Region"), "fit_range")
        form = form_for(layout, tr("Automatic detection"))
        self.chkRegion = self._check(form, "enable_region_detection", tr("Detect regions automatically"))
        from .take_detection import DetectionPreset

        presets = DetectionPreset()
        presets.select(RegionSettings.from_config(self.settings))
        self.fields["region_auto"] = presets.automatic
        form.addRow(tr("Preset"), presets)
        mode = self._combo(form, "region_mode", tr("Split at"), [(tr("Silence"), "silence"), (tr("Transients"), "transient")])
        self.sbThreshold = self._number(form, "region_threshold_db", tr("Threshold"), -120, 0, 1, -80.0, " dB")
        self.sbMinGap = self._number(form, "region_min_gap_ms", tr("Minimum gap"), 10, 1000, 10, 100, " ms")
        self.sbMinDur = self._number(form, "region_min_dur_ms", tr("Minimum duration"), 2, 2000, 5, 50, " ms")

        def apply_preset(index):
            if params := presets.itemData(index):
                level, gap, duration, split = params
                self.sbThreshold.setValue(level)
                self.sbMinGap.setValue(gap)
                self.sbMinDur.setValue(duration)
                mode.setCurrentIndex(mode.findData(split))
                presets.setCurrentIndex(index)

        region_form = form

        def show_detection_controls():
            enabled = self.chkRegion.isChecked()
            presets.setEnabled(enabled)
            for control in (mode, self.sbThreshold, self.sbMinGap, self.sbMinDur):
                region_form.setRowVisible(control, not presets.automatic())
                control.setEnabled(enabled and not presets.automatic())

        presets.activated.connect(apply_preset)
        for control in (self.sbThreshold, self.sbMinGap, self.sbMinDur):
            control.valueChanged.connect(presets.custom)
        mode.currentIndexChanged.connect(presets.custom)
        presets.currentIndexChanged.connect(show_detection_controls)
        self.chkRegion.toggled.connect(show_detection_controls)
        show_detection_controls()
        form = form_for(layout, tr("Takes and Detect events"))
        self.sbPreRoll = self._number(form, "take_pre_ms", tr("Pre-roll"), 0, 5000, 5, 0, " ms")
        self.sbPostRoll = self._number(form, "take_post_ms", tr("Post-roll"), 0, 5000, 5, 0, " ms")
        sync = self._combo(form, "take_sync", tr("Sync point"), [
            (tr("Start"), "start"), (tr("Onset"), "onset"), (tr("Peak"), "peak"),
            (tr("RMS peak · 20 ms"), "rms_peak"), (tr("Manual"), "manual"),
        ])
        offset = self._number(form, "take_manual_ms", tr("Offset from detected start"), -5000, 5000, 1, 0, " ms")
        sync.currentIndexChanged.connect(lambda: offset.setEnabled(sync.currentData() == "manual"))
        offset.setEnabled(sync.currentData() == "manual")
        layout = self._page(tr("Appearance"), "layout")
        form = form_for(layout, tr("Interface"))
        self.cbTheme = self._combo(
            form, "theme", tr("Theme"),
            [(tr("Dark"), "dark"), (tr("Light"), "light"), (tr("High contrast"), "contrast"),
             (tr("Graphite"), "graphite"), ("SIGNAL / 04", "signal")],
        )
        self._accent_key = theme.accent_key(self.cbTheme.currentData())
        self.cbColor = self._combo(
            form,
            self._accent_key,
            tr("Accent color"),
            [
                (tr("Sky"), "#a8ddfd"),
                (tr("Forest green"), "#3d6e3d"),
                (tr("Ocean blue"), "#2d5a8e"),
                (tr("Crimson red"), "#8e2d2d"),
                (tr("Amber gold"), "#8e7a2d"),
                (tr("Royal purple"), "#5e2d8e"),
                (tr("Teal"), "#2d7a7a"),
                (tr("Slate"), "#4a5568"),
                (tr("Lime"), theme.GRAPHITE_ACCENT),
            ],
        )
        self.cbTheme.currentIndexChanged.connect(self._switch_accent)
        self.signalPreview = SignalPreview()
        form.addRow(self.signalPreview)
        self.cbColor.currentIndexChanged.connect(self._preview_accent)
        self.cbTheme.currentIndexChanged.connect(self._preview_accent)
        self._preview_accent()
        families = [
            "Segoe UI",
            "Consolas",
            "Arial",
            "Tahoma",
            "Verdana",
            "Calibri",
            "Courier New",
            "Helvetica",
            "Monaco",
            "Menlo",
        ]
        font_choices = [(tr("Default (Inter + Noto Sans SC)"), DEFAULT_FONT_FAMILY)]
        font_choices.extend((name, name) for name in families)
        self.cbFont = self._combo(form, "font_family", tr("Font family"), font_choices)
        self.sbSize = self._number(
            form, "font_size", tr("Font size"), 9, theme.MAX_FONT_SIZE, 1, DEFAULT_FONT_SIZE, " px"
        )
        matches = form_for(layout, tr("Search results"))
        self.highlightMatches = self._check(matches, "highlight_matches", tr("Highlight search matches"))
        self.highlightText = self._check(matches, "highlight_text", tr("Text color"))
        self.highlightBackground = self._check(matches, "highlight_background", tr("Background color"))
        for control in (self.highlightText, self.highlightBackground):
            control.setEnabled(self.highlightMatches.isChecked())
            self.highlightMatches.toggled.connect(control.setEnabled)
        layout = self._page(tr("Storage"), "folder")
        self.storageIndex = self.pages.count() - 1
        self.locations = {}
        for key, title, default in [
            ("db_dir", tr("Database"), self.paths.data),
            ("cache_dir", tr("Waveform and analysis cache"), self.paths.cache),
            ("transfer_dir", tr("Transfer"), self.paths.transfer),
        ]:
            form = form_for(layout, title)
            field = QLineEdit(settings.get(key, ""))
            field.setAccessibleName(title + tr(" folder"))
            field.setPlaceholderText(str(default))
            field.setClearButtonEnabled(True)
            field.setMinimumWidth(80)
            row = QHBoxLayout()
            row.addWidget(field, 1)
            browse = QPushButton(tr("Browse…"))
            browse.setAutoDefault(False)
            browse.clicked.connect(lambda checked=False, f=field: self._browse(f))
            row.addWidget(browse)
            reset = QPushButton(tr("Default"))
            reset.setAutoDefault(False)
            reset.setAccessibleName(tr("Restore default ") + title.lower() + tr(" folder"))
            browse.setAccessibleName(tr("Choose ") + title.lower() + tr(" folder"))
            reset.clicked.connect(field.clear)
            row.addWidget(reset)
            form.addRow(row)
            self.locations[key] = (field, default)
            active_path = str(self.active.get(key) or default)
            if key == "cache_dir" and self.active.get(key):
                active_path = str(Path(active_path) / "SoundExplorerCache")
            current = note(tr("In use  ·  ") + active_path)
            current.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            current.setToolTip(active_path)
            if key == "transfer_dir":
                self.current_transfer = current
            form.addRow(current)
            if key == "cache_dir":
                form.addRow(note(tr("Custom locations use a SoundExplorerCache subfolder.")))
            field.textChanged.connect(self._restart_notice)
        self.leDB, self.leCache, self.leTR = [f for f, _ in self.locations.values()]
        layout.addWidget(
            note(
                tr("Transfer changes on save. Database and cache changes take effect after restart. Existing files stay in place.")
            )
        )
        self._integrations(self._page(tr("Integrations"), "plug"), parent)
        self.shortcutIndex = self.pages.count()
        self.nav.addItem(QListWidgetItem(icon("keyboard"), tr("Shortcuts")))
        self.shortcuts = ShortcutPage(parent or self)
        self.shortcutSearch = self.shortcuts.search
        self.pages.addWidget(self.shortcuts)
        self._help(self._page(tr("Help"), "book"))
        updates = form_for(self._page(tr("Updates"), "clock"), tr("Current version  ·  {0}", __version__))
        self._check(updates, "auto_check_updates", tr("Automatically check for updates at startup"))
        updates.addRow(UpdateCheck())
        self._feedback(self._page(tr("Feedback"), "feedback"))
        self._about(self._page(tr("About"), "info"))
        footer = QWidget()
        footer.setObjectName("settingsFooter")
        bottom = QHBoxLayout(footer)
        bottom.setContentsMargins(16, 12, 16, 12)
        self.message = note("", "warning")
        self.notice_timer = QTimer(self, singleShot=True, interval=2500)
        self.notice_timer.timeout.connect(self.message.clear)
        bottom.addWidget(self.message, 1)
        self.buttons = QWidget()
        actions = QHBoxLayout(self.buttons)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(10)
        cancel = SettingsAction(tr("Cancel"))
        cancel.clicked.connect(self.reject)
        self.apply_button = SettingsAction(tr("Apply"))
        self.apply_button.clicked.connect(self.apply)
        save = QPushButton(tr("Save"))
        save.setDefault(True)
        save.setObjectName("savePreferences")
        save.clicked.connect(self.accept)
        for button in (cancel, self.apply_button, save):
            button.setMinimumWidth(82)
            actions.addWidget(button)
        bottom.addWidget(self.buttons)
        content.addWidget(footer)
        self._restart_notice()
        self.nav.setCurrentRow(0)

    def _page(self, title, symbol):
        item = QListWidgetItem(icon(symbol), title)
        self.nav.addItem(item)
        area = QScrollArea()
        area.setWidgetResizable(True)
        page = QWidget()
        page.setObjectName("preferencesPage")
        layout = QVBoxLayout(page)
        layout.setAlignment(Qt.AlignTop)
        area.setObjectName("settingsScroll")
        layout.setContentsMargins(16, 6, 16, 16)
        layout.setSpacing(10)
        area.setWidget(page)
        self.pages.addWidget(area)
        return layout

    def _check(self, form, key, title, default=True):
        box = AccentCheckBox(title)
        box.setChecked(self.settings.get(key, default))
        self.fields[key] = box.isChecked
        form.addRow(box)
        return box

    def _preview_accent(self):
        visible = self.cbTheme.currentData() == "signal"
        form = self.signalPreview.parentWidget().layout()
        form.setRowVisible(self.signalPreview, visible)
        if visible:
            self.signalPreview.set_accent(self.cbColor.currentData())

    def _switch_accent(self):
        key = theme.accent_key(self.cbTheme.currentData())
        if key == self._accent_key:
            return
        self.settings[self._accent_key] = self.cbColor.currentData()
        if self._accent_key == "signal_accent_color":
            self.cbColor.removeItem(self.cbColor.findData(theme.SIGNAL_ACCENT))
        self.fields[key] = self.fields.pop(self._accent_key)
        self._accent_key = key
        self._select_option(self.cbColor, key, theme.DEFAULT_ACCENT)

    def _select_option(self, combo, key, default):
        if key == "signal_accent_color":
            default = theme.SIGNAL_ACCENT
            if combo.findData(default) < 0:
                combo.addItem(tr("Acid lime"), default)
        if key == "graphite_accent_color":
            default = theme.GRAPHITE_ACCENT
        current = self.settings.get(key, default)
        if combo.findData(current) < 0:
            combo.addItem(tr("Custom") if key.endswith("accent_color") else current, current)
        combo.setCurrentIndex(combo.findData(current))

    def _combo(self, form, key, title, options):
        combo = QComboBox()
        for label, value in options:
            combo.addItem(label, value)
        self._select_option(combo, key, options[0][1])
        self.fields[key] = combo.currentData
        form.addRow(title, combo)
        return combo

    def _number(self, form, key, title, low, high, step, default, suffix):
        value = DragDoubleSpinBox() if isinstance(default, float) else DragSpinBox()
        value.setRange(low, high)
        value.setSingleStep(step)
        value.setValue(self.settings.get(key, default))
        value.setSuffix(suffix)
        self.fields[key] = value.value
        form.addRow(title, value)
        return value

    def _browse(self, field):
        chosen = QFileDialog.getExistingDirectory(self, tr("Select folder"), field.text() or field.placeholderText())
        if chosen:
            field.setText(chosen)

    def _notice(self, text, *, saved=False):
        self.notice_timer.stop()
        name = "secondary" if saved else "warning"
        if self.message.objectName() != name:
            self.message.setObjectName(name)
            self.message.style().unpolish(self.message)
            self.message.style().polish(self.message)
        self.message.setText(text)
        if saved:
            self.notice_timer.start()

    def _restart_notice(self):
        self.language_changed = self.cbLanguage.currentData() != self.active.get("language", "en")
        self.restart = self.language_changed or any(
            (key == "cache_dir" and bool(f.text().strip()) != bool(self.active.get(key)))
            or Path(f.text().strip() or default) != Path(self.active.get(key) or default)
            for key, (f, default) in self.locations.items()
            if key != "transfer_dir"
        )
        if self.language_changed:
            self._notice("Restart to apply changes. / 重启后生效")
        else:
            self._notice(tr("Restart required for database or cache changes.") if self.restart else "")

    def accept(self):
        if self.apply():
            super().accept()

    def apply(self):
        if not self.body.isEnabled():
            return False
        draft = self.settings | {key: read() for key, read in self.fields.items()} | self.audioPanel.gather()
        if self.shortcuts.commands:
            draft["shortcut_keys"] = self.shortcuts.overrides()
        draft["settings_geometry"] = bytes(self.saveGeometry().toBase64()).decode("ascii")
        for key, (field, default) in self.locations.items():
            value = field.text().strip()
            path = Path(value or default)
            if key == "cache_dir" and value and (path / "SoundExplorerCache").exists():
                path = path / "SoundExplorerCache"
            if value and (not path.is_absolute() or not path.is_dir() or not os.access(path, os.W_OK)):
                self.nav.setCurrentRow(self.storageIndex)
                field.setFocus()
                self._notice(tr("Select an existing writable {0} or use Default.", field.accessibleName().lower()))
                return False
            draft[key] = value
        if self.persist and not self.persist(draft):
            self._notice(tr("Could not save settings. Check the configuration file and folder permissions."))
            return False
        self.settings = draft
        self.audioPanel.mark_applied()
        if self.restart:
            self._restart_notice()
        else:
            self._notice(tr("Settings saved"), saved=True)
        self.applied.emit()
        self._access_applied()
        transfer = str(self.active.get("transfer_dir") or self.paths.transfer)
        self.current_transfer.setText(tr("In use  ·  ") + transfer)
        self.current_transfer.setToolTip(transfer)
        return True

    def _integrations(self, layout, parent):
        form = form_for(layout, tr("Local MCP server"))
        enable = self._check(form, "mcp_enabled", tr("Enable agent connections"))
        background = self._check(form, "mcp_background", tr("Allow background search when the window is closed"))
        background.setToolTip(tr("Authorized libraries only. The worker exits after 90 idle seconds. No playback or exports."))
        matching = self._check(form, "mcp_matching", "允许 AI 离线匹配参考 WAV 和 Loop 切片" if is_chinese()
                               else "Allow offline WAV and Loop matching")
        matching.setToolTip("仅匹配授权库，不授予音频导出权限。" if is_chinese()
                            else "Authorized libraries only. Does not grant audio export.")
        matching.setEnabled(enable.isChecked())
        enable.toggled.connect(matching.setEnabled)
        background.setEnabled(enable.isChecked())
        enable.toggled.connect(background.setEnabled)
        self.connection_note = note("")
        form.addRow(tr("Current status"), self.connection_note)
        self.pending_note = note("", "warning")
        form.addRow(self.pending_note)
        form.addRow(
            note(
                tr("Local processes running as you can request allowed operations. Saving access disconnects current clients.")
            )
        )
        form = form_for(layout, tr("MCP clients  ·  SoundExplorer v{0}", __version__))
        self.mcp_clients = {client: McpClientRow(client, self.paths) for client in (CODEX, HARNESS)}
        for row in self.mcp_clients.values():
            form.addRow(row)
        actions = QHBoxLayout()
        copy = QPushButton(tr("Copy MCP configuration"))
        copy.setAutoDefault(False)
        copy.clicked.connect(self._copy_mcp)
        actions.addWidget(copy, 1)
        refresh = QPushButton(tr("Refresh"))
        refresh.setAutoDefault(False)
        for row in self.mcp_clients.values():
            refresh.clicked.connect(row.refresh)
        actions.addWidget(refresh)
        form.addRow(actions)
        self.install_note = note(
            tr("Registration is immediate. Save permissions separately. Restart clients after a SoundExplorer update.")
        )
        form.addRow(self.install_note)
        form = form_for(layout, tr("Allowed libraries"))
        form.addRow(
            note(
                tr("Clients can see library names and access settings. Select libraries to share their file names, metadata and shared collection names.")
            )
        )
        self.library_boxes = {}
        selected = self.settings.get("mcp_libraries", [])
        if parent and hasattr(parent, "dbmgr"):
            for name in parent.dbmgr.list_libs():
                box = AccentCheckBox(self.fontMetrics().elidedText(name, Qt.ElideMiddle, 300))
                box.setAccessibleName(name)
                box.setToolTip(name)
                box.setChecked(isinstance(selected, list) and name in selected)
                form.addRow(box)
                self.library_boxes[name] = box
            self.fields["mcp_libraries"] = lambda: [n for n, b in self.library_boxes.items() if b.isChecked()]
        form = form_for(layout, tr("Workspace"))
        workspace = self._check(form, "mcp_workspace", tr("Control selections and tabs"))
        workspace.setToolTip(tr("Show candidates, select files and clips, and open collections."))
        self._check(form, "mcp_collections", tr("Create and add to collections"), False)
        self._check(form, "mcp_playback", tr("Control local playback"))
        self._check(form, "mcp_audio", tr("Share audio previews with clients"), False)
        self._check(form, "mcp_handoff", tr("Allow confirmed source WAV exports to Transfer"), False)
        form = form_for(layout, "REAPER")
        reaper = self._check(form, "mcp_reaper", tr("Connect to REAPER"), False)
        self._check(form, "mcp_render", tr("Allow approved WAV exports"), False)
        self._bridge_installer(form)
        test = self.bridge_test = QPushButton()
        test.setAutoDefault(False)
        summary = self.bridge_summary = note("")
        form.addRow(test)
        form.addRow(summary)
        timer = QTimer(self, interval=80)

        def permissions():
            return {key: read() for key, read in self.fields.items() if key.startswith("mcp_")}

        saved = permissions()

        def update_status():
            hub = getattr(parent, "automation", None)
            live = hub and hub.server.isListening()
            self.connection_note.setText(tr("Listening  ·  {0} connections", len(hub.clients)) if live else tr("Offline"))
            pending = saved != permissions()
            if saved["mcp_enabled"] != enable.isChecked():
                message = tr("Save to enable connections.") if enable.isChecked() else tr("Save to disconnect and go offline.")
            else:
                message = tr("Access changes pending.") if pending else ""
            self.pending_note.setText(message)
            self.pending_note.setVisible(bool(message))
            ready = enable.isChecked() and reaper.isChecked()
            test.setText(tr("Save access && test bridge") if pending else tr("Test bridge connection"))
            test.setEnabled(bool(ready and parent and (not pending or self.persist)))
            if not ready:
                summary.setText(tr("Enable agent connections and Connect to REAPER to test."))
            elif pending:
                summary.setText(tr("This saves all MCP permissions and library access before testing."))
            elif not live:
                summary.setText(tr("MCP is offline. Save settings to retry the connection."))
            else:
                summary.setText(tr("Start REAPER with the bridge installed, then test the connection."))

        def check_bridge():
            draft = permissions()
            if draft != saved:
                if not self.persist or not self.persist(parent._settings | draft):
                    summary.setText(tr("Could not save access. Check configuration folder permissions."))
                    return
                parent._settings.update(draft)
                self.settings.update(draft)
                saved.update(draft)
                parent._configure_automation()
            update_status()
            hub = getattr(parent, "automation", None)
            if not hub or not hub.server.isListening() or not parent._settings.get("mcp_reaper"):
                return
            self.bridge_check = hub.probe_bridge()
            test.setEnabled(False)
            summary.setText(tr("Waiting for REAPER…"))
            timer.start()

        def checked():
            if not self.bridge_check.done():
                return
            timer.stop()
            update_status()
            try:
                state = self.bridge_check.result()
                summary.setText(tr("Connected  ·  {0}  ·  {1} tracks", state['project_name'], len(state['tracks'])))
            except Exception:
                summary.setText(tr("No reply. Check the resource folder, install the bridge and restart REAPER."))

        def access_changed():
            timer.stop()
            update_status()

        def applied():
            saved.update(permissions())
            access_changed()

        self._access_applied = applied
        timer.timeout.connect(checked)
        test.clicked.connect(check_bridge)
        for box in layout.parentWidget().findChildren(QCheckBox):
            box.toggled.connect(access_changed)
        update_status()

    def _bridge_installer(self, form):
        bridge = self.paths.install / "integrations" / "reaper" / BRIDGE
        saved = self.settings.get("reaper_resource_dir", "")
        folder = QLineEdit(str(resource_folder(saved)))
        folder.setAccessibleName(tr("REAPER resource folder"))
        folder.setMinimumWidth(80)
        folder.setReadOnly(True)
        folder.setCursorPosition(0)
        folder.setToolTip(folder.text())
        folder.textChanged.connect(folder.setToolTip)
        row = QHBoxLayout()
        row.addWidget(folder, 1)
        browse = QPushButton(tr("Browse…"))
        browse.setAccessibleName(tr("Choose REAPER resource folder"))
        browse.setAutoDefault(False)
        row.addWidget(browse)
        form.addRow(tr("Resource folder"), row)

        def choose_folder():
            selected = QFileDialog.getExistingDirectory(
                self, tr("REAPER resource folder (contains reaper.ini)"), folder.text()
            )
            if selected:
                folder.setText(str(Path(selected)))
                folder.setCursorPosition(0)
                self.fields["reaper_resource_dir"] = folder.text
                feedback.setText(tr("Install for this folder, then restart REAPER."))

        browse.clicked.connect(choose_folder)
        actions = QHBoxLayout()
        actions.setSpacing(6)
        install = QPushButton(tr("Install bridge && auto-start"))
        disable = QPushButton(tr("Disable auto-start"))
        if self.fontMetrics().horizontalAdvance(install.text() + disable.text()) > 320:
            actions.setDirection(QHBoxLayout.TopToBottom)
        for button in (install, disable):
            button.setAutoDefault(False)
            actions.addWidget(button, 1)
        form.addRow(actions)
        feedback = note(tr("Installation updates the startup script immediately. Restart REAPER once to run the bridge."))
        form.addRow(feedback)

        def configure(enabled):
            try:
                changed = configure_startup(Path(folder.text()), bridge if enabled else None)
            except BridgeInstallError as error:
                feedback.setText(str(error))
                return
            self.fields["reaper_resource_dir"] = folder.text
            if enabled:
                status = tr("Bridge installed") if changed else tr("Auto-start already enabled")
                feedback.setText(tr("{0}. Restart REAPER once, then test the connection.", status))
            else:
                feedback.setText(tr("Auto-start disabled. Restart REAPER to stop a running bridge."))

        install.clicked.connect(lambda: configure(True))
        disable.clicked.connect(lambda: configure(False))
        reveal = QPushButton(tr("Open bridge folder"))
        reveal.setAutoDefault(False)
        reveal.clicked.connect(lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(bridge.parent))))
        form.addRow(reveal)

    def _copy_mcp(self):
        server = server_config(self.paths)
        QApplication.clipboard().setText(
            json.dumps({"mcpServers": {"soundexplorer": server}}, indent=2, ensure_ascii=False)
        )
        self.install_note.setText(tr("Configuration copied. Merge the soundexplorer entry in your client."))

    def _help(self, layout):
        _support_page(layout)
        overview = _card(layout, tr("Getting started"))
        row = QHBoxLayout()
        row.addWidget(note(tr("From library to DAW"), "supportTitle"), 1)
        keys = SettingsAction(tr("View shortcuts"), "keyboard")
        keys.clicked.connect(self._show_shortcuts)
        row.addWidget(keys)
        overview.addLayout(row)
        overview.addWidget(
            note(tr("Find a sound, audition a selection, then save a Clip or drag a WAV into your session."))
        )
        topics = [
            (
                "folder_open",
                tr("Build a library"),
                tr("Choose <b>Library &gt; Add folder</b> or drop files onto the results. Scanning and analysis run in the background. Use folders, collections and filters to narrow the results. Right-click a sound and choose <b>Show in Library</b> or click its cover in Info to browse its imported folder. Right-click a column heading to edit columns. To assign UCS tags, select files and choose <b>Edit Metadata</b> from the context menu."),
            ),
            (
                "search",
                tr("Search and compare"),
                tr("Focus <b>Search</b>{search}. Quote phrases and prefix excluded words with a minus sign. Press Enter to save a search in History. Open a new tab{new_tab} to compare results or use <b>View &gt; Save layout</b> to keep your workspace. "
                "Use <b>dur:</b> for files, <b>take:&lt;0.5s</b> or <b>take:200ms-1s</b> for individual sounds and <b>takes:&gt;=5</b> for the count per file. Add keywords first to limit the initial scan."),
            ),
            (
                "listen",
                tr("Audition a selection"),
                tr("Enable <b>Play automatically on selection</b> in Playback to audition files in List and Space. Drag across the upper 80% of the waveform or Shift+drag anywhere. Drag the dial vertically, edit speed or pitch, or use <b>Reverse</b>{reverse}. The reset arrow restores forward playback at 100%. Click or press Esc to clear the selection. "
                "Enable <b>Take</b> to click a detected sound or step through takes{previous_region}{next_region}. "
                "Adjust detection, pre-roll and post-roll in <b>Settings &gt; Region</b>. "
                "Right-click a take to split, merge or adjust its boundaries. Right-click a gap to start a take that ends at the next take or the end of the file. "
                "The adjacent menu has playback and sync options. "
                "With no detected takes, ordinary playback uses the whole file."),
            ),
            (
                "dice",
                tr("Random playback and monitoring"),
                tr("Click the dice{random} to repeat your last random action. Use the arrow beside the dice to choose files, takes or parameters, shuffle without repeats, edit ranges, lock values and save presets. Save the current variation with <b>Add Clip</b>. "
                "Click <b>L</b> or <b>R</b> on the waveform to mute that side and hear the other in the center. Click again to restore stereo. Choose a monitor mode above the EQ. Set the <b>Match</b> target and LFE mix in <b>Settings &gt; Playback</b>.")
            ),
            (
                "compare",
                tr("Compare A and B"),
                tr("Select a sound and click an empty <b>A</b> or <b>B</b> to store it. Click a blue slot to play it, or its close button to clear it. Right-click a file and choose <b>Set A</b> or <b>Set B</b> to replace a reference."),
            ),
            (
                "sidebar_right",
                tr("Save and recall Clips"),
                tr("Use <b>Add Clip</b>{add_clip} to save the range and audition settings. Open <b>Clips</b>{show_clips} and double-click a clip to recall it. Keep the source file available. Delete removes the selected clips from the list."),
            ),
            (
                "loop",
                tr("Make seamless loops"),
                tr("Select a waveform range and open <b>Loop Maker</b>. This stops main playback. "
                "Drag IN or OUT to trim, or drag inside to move. Click the waveform to cue playback. "
                "Use <b>Ctrl+Z</b> to undo and <b>Ctrl+Y</b> to redo. "
                "Scroll over <b>Cross Fade</b> to adjust by 10 ms, or hold <b>Shift</b> for 1 ms. "
                "Use the wheel over <b>Loop seam</b> to zoom all channels together. "
                "Set a target or choose <b>Auto length</b>, then click <b>Find loops</b>. "
                "Multiple results share a transition so each can repeat or lead into any other. "
                "<b>Align duration</b> matches checked loops to the target, including the fade and playback speed. "
                "Click a row and press <b>Space</b> to play or stop. Checked loops play in sequence or shuffle each round, "
                "starting with the selected row. An unchecked row plays alone. "
                "<b>Add Clips</b> saves checked rows. Drag a row to a DAW track to export just that loop. "
                "Both DAW buttons at the bottom include every row. "
                "Choose <b>Use selected</b> to keep one. Right-click a saved Clip to reopen its loop settings."),
            ),
            (
                "create",
                tr("Create layered sounds"),
                tr("In <b>Create</b>, choose libraries, enter keywords and press <b>Enter</b>. "
                "Each recording supplies one matching Take when available. <b>Transient Sync</b> aligns attacks with swell peaks and pauses random offset. Right-click a layer to <b>Show in List</b> or a group to <b>Make variations</b>. You can also drag 2 to 8 results to <b>Create</b>. Each mode keeps its own results and history. <b>Clear</b> empties the current batch. Replace the current Original or append new layers, up to 8 in total. Drag an Original waveform horizontally or right-click for a precise offset. Drag its name to your DAW. Lock a variation to keep it through edits and rerolls. "
                "Drag a value up or down to adjust it. Changes apply automatically. Undo or redo from the top left. "
                "Select a group title or layers and press <b>Space</b> to listen. Ctrl toggles selection, Shift extends it. Shift + wheel scrolls sideways. "
                "Drag the selection to your DAW and choose separate tracks if prompted. <b>Send to DAW</b> adds missing tracks in REAPER. <b>Save compound Clip</b> keeps the full group. Keep the source files for editing."),
            ),
            (
                "play",
                tr("Layer Clips and make variations"),
                tr("Select 2 to 8 Clips, then right-click and choose <b>Layers &amp; Variations</b>. Double-click "
                "a layer to hear it alone. Bind a <b>Pool</b>, replace one layer or roll its parameters. "
                "Lock layers to keep them fixed. <b>Generate</b> uses the Preset row. Check variations to collect "
                "or export, then use <b>Open preset or results</b> in Clips to recall them."),
            ),
            (
                "undock",
                tr("Transfer to your DAW"),
                tr("Drag from the <b>bottom 20%</b> of the waveform. Start inside a selection to transfer that range, or in a detected region to transfer the region. SoundExplorer writes the WAV to your Transfer folder."),
            ),
            (
                "ucs",
                tr("Edit metadata"),
                tr("Select files and choose <b>Tools &gt; Edit metadata</b>{metadata}. Check the paths before writing embedded tags to WAV, MP3 or FLAC files. Cancel stops before the next file."),
            ),
        ]
        paragraphs = []
        for symbol, title, body in topics:
            section = QVBoxLayout()
            section.setSpacing(5)
            section.addLayout(_heading(symbol, title))
            paragraph = note("", "guideBody")
            paragraph.setTextFormat(Qt.RichText)
            paragraph.setIndent(0)
            section.addWidget(paragraph)
            layout.addLayout(section)
            paragraphs.append((paragraph, body))

        def render():
            hints = defaultdict(
                str, {r.command: f" ({escape(r.key)})" if r.key else "" for r in self.shortcuts.commands}
            )
            for paragraph, body in paragraphs:
                paragraph.setText(body.format_map(hints))

        self.shortcuts.changed.connect(render)
        render()

    def _show_shortcuts(self):
        self.nav.setCurrentRow(self.shortcutIndex)
        self.shortcutSearch.setFocus()
        self.shortcutSearch.selectAll()

    def _feedback(self, layout):
        _support_page(layout)
        report = _card(layout, "GitHub Issues")
        header = _heading("issues", "GitHub Issues")
        issues = SettingsAction(tr("Open GitHub Issues"), "undock")
        issues.setLayoutDirection(Qt.RightToLeft)
        header.addWidget(issues)
        report.addLayout(header)
        report.addWidget(
            note(
                tr("Copy your report and paste it into a new public issue. Include steps to reproduce a bug or describe the feature you need."),
                "guideBody",
            )
        )
        draft = QPlainTextEdit()
        draft.setObjectName("reportDraft")
        draft.setTabChangesFocus(True)
        draft.setPlaceholderText(tr("What did you do? What did you expect? What happened instead?"))
        draft.setAccessibleName(tr("Feedback draft"))
        draft.setFixedHeight(max(152, self.fontMetrics().lineSpacing() * 6 + 20))
        draft.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        report.addWidget(draft)
        copy = SettingsAction(tr("Copy feedback report"), "copy")
        copy.setEnabled(False)
        copy_row = QHBoxLayout()
        copy_row.addWidget(note(tr("Includes SoundExplorer {0}", __version__)), 1)
        copy_row.addWidget(copy)
        report.addLayout(copy_row)

        def copy_report():
            QApplication.clipboard().setText(f"SoundExplorer {__version__}\n" + draft.toPlainText().strip())
            copy.setIcon(icon("tick"))
            copy.setText(tr("Report copied"))

        def edited():
            copy.setEnabled(bool(draft.toPlainText().strip()))
            copy.setIcon(icon("copy"))
            copy.setText(tr("Copy feedback report"))

        copy.clicked.connect(copy_report)
        draft.textChanged.connect(edited)
        _connect_link(report, issues, QUrl(GITHUB.removesuffix("releases/") + "issues"))
        logs = _card(layout, tr("Application logs"))
        header = _heading("folder_open", tr("Application logs"))
        reveal = SettingsAction(tr("Open log folder"), "folder")
        header.addWidget(reveal)
        logs.addLayout(header)
        path = ElidedLabel()
        path.setObjectName("secondary")
        path.setText(str(self.paths.logs))
        path.setTextInteractionFlags(Qt.TextSelectableByMouse)
        logs.addWidget(path)
        _connect_link(logs, reveal, QUrl.fromLocalFile(str(self.paths.logs)))
        layout.addStretch()

    def _about(self, layout):
        _support_page(layout)
        identity = QHBoxLayout()
        identity.setSpacing(16)
        logo = QLabel()
        product_icon = QIcon(str(self.paths.resource / "icon.ico"))
        if product_icon.isNull():
            product_icon = self.windowIcon()
        logo.setPixmap(product_icon.pixmap(QSize(56, 56), self.devicePixelRatioF()))
        logo.setAccessibleName("SoundExplorer")
        identity.addWidget(logo)
        title = QVBoxLayout()
        title.setSpacing(4)
        title.addWidget(note("SoundExplorer", "productName"))
        title.addWidget(note(tr("Search, audition and transfer sound effects to your DAW.")))
        identity.addLayout(title, 1)
        layout.addSpacing(6)
        layout.addLayout(identity)
        details = _card(layout, tr("Product information"))
        for label, value in ((tr("Version"), __version__), (tr("Platform"), "Windows x64"), (tr("Developer"), "Meidios")):
            line = QHBoxLayout()
            line.addWidget(note(label, "secondary"), 1)
            line.addWidget(note(value, "product"))
            details.addLayout(line)
        divider = QFrame()
        divider.setObjectName("supportDivider")
        divider.setFixedHeight(1)
        layout.addWidget(divider)
        for symbol, label, link in (
            ("globe", tr("Product website"), "https://www.meidios.cc/products/?app=soundexplorer"),
            ("clock", tr("Release notes"), GITHUB),
        ):
            card = _card(layout, label)
            line = _heading(symbol, label)
            url = QUrl(link)
            open_link = SettingsAction(url.host().removeprefix("www."), "undock")
            open_link.setLayoutDirection(Qt.RightToLeft)
            open_link.setAccessibleName(tr("Open {0} on {1}", label, url.host()))
            line.addWidget(open_link)
            card.addLayout(line)
            _connect_link(card, open_link, url)


def _support_page(layout):
    layout.setContentsMargins(13, 4, 13, 14)
    layout.setSpacing(14)


def _card(layout, name):
    panel = QWidget()
    panel.setObjectName("preferencesCard")
    panel.setAccessibleName(name)
    content = QVBoxLayout(panel)
    content.setContentsMargins(16, 14, 16, 14)
    content.setSpacing(10)
    layout.addWidget(panel)
    return content


def _heading(symbol, title):
    row = QHBoxLayout()
    row.setSpacing(9)
    image = QLabel()
    image.setPixmap(icon(symbol).pixmap(QSize(18, 18), image.devicePixelRatioF()))
    row.addWidget(image)
    row.addWidget(note(title, "supportHeading"), 1)
    return row


def _connect_link(layout, button, url):
    error = note("", "warning")
    error.hide()
    layout.addWidget(error)
    button.setToolTip(url.toLocalFile() if url.isLocalFile() else url.toDisplayString())

    def launch():
        if url.isLocalFile() and not Path(url.toLocalFile()).is_dir():
            error.setText(tr("The log folder is unavailable. Check the path above."))
        elif QDesktopServices.openUrl(url):
            error.hide()
            return
        elif url.isLocalFile():
            error.setText(tr("Could not open the log folder. Open the path above in File Explorer."))
        else:
            error.setText(tr("Could not open your browser. Visit {0}", url.toDisplayString()))
        error.show()

    button.clicked.connect(launch)
